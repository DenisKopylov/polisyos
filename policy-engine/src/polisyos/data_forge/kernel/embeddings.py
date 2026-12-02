"""Shared encode/index mechanics and generation publication for embeddings."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import numpy as np

from polisyos.data_forge.kernel.io.atomic import atomic_commit_path, atomic_write_json
from polisyos.data_forge.kernel.io.generation_basis import (
    GENERATION_BASIS_SCHEMA_VERSION,
    GenerationIdentity,
    build_generation_basis,
    generation_basis_matches_members,
)
from polisyos.data_forge.kernel.io.hashing import sha256_bytes, sha256_file
from polisyos.data_forge.kernel.runtime import pause_between_batches

GENERATION_SELECTOR_FILENAME = "embedding_generation.json"
GENERATION_ROOT_DIRNAME = "embedding_generations"
GENERATION_SELECTOR_SCHEMA_VERSION = "policyos.embedding_selector.v1"
GENERATION_INVENTORY_SCHEMA_VERSION = "policyos.embedding_inventory.v1"
EmbeddingGenerationStatus = Literal["complete", "empty_generation", "legacy"]
_GENERATION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class EmbeddingCompatibilityProjectionError(OSError):
    """A selected generation succeeded but a flat compatibility copy failed.

    The selected generation remains authoritative; ``target`` names the flat
    projection that could not be refreshed. Earlier flat copies may have changed.
    """

    def __init__(self, generation_id: str, target: Path, cause: OSError) -> None:
        self.generation_id = generation_id
        self.target = target
        super().__init__(f"compatibility copy failed after publication: {target}: {cause}")


class _EmbeddingIndexAdmissionError(ValueError):
    """Internal typed refusal from the selected matrix/native-index admission."""

    def __init__(
        self,
        code: Literal[
            "selected_generation_unavailable",
            "selected_generation_matrix_mismatch",
            "selected_generation_index_mismatch",
            "selected_generation_index_unreadable",
            "selected_generation_backend_unavailable",
        ],
    ) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class EmbeddingGenerationRef:
    """Validated paths and identity for one readable embedding generation."""

    generation_id: str
    status: EmbeddingGenerationStatus
    root_dir: Path
    embeddings_path: Path
    index_path: Path | None
    ids_path: Path | None
    basis_path: Path | None
    inventory_path: Path | None
    selector_path: Path | None
    ids: tuple[str, ...]
    dimension: int
    inventory: dict[str, object]
    selected: bool


def build_embedding_index(
    *,
    rows: Sequence[tuple[object, str]],
    embeddings_path: Path,
    index_path: Path,
    embedding_model: str,
    embedding_device: str,
    embedding_dimension: int = 1024,
    embedding_batch_size: int = 32,
    thermal_pause_seconds: float = 0.0,
) -> tuple[int, int]:
    """Encode prepared ``(id, text)`` rows and write the legacy index pair.

    The caller owns row selection, text projection, and output naming.  This
    helper only owns the common encode/index operation and deliberately does
    not publish a generation or update a manifest.
    """
    if not rows:
        return 0, int(embedding_dimension)

    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(embedding_model, device=embedding_device)
    return _build_embedding_index_with_encoder(
        rows=rows,
        embeddings_path=embeddings_path,
        index_path=index_path,
        encoder=model,
        embedding_dimension=embedding_dimension,
        embedding_batch_size=embedding_batch_size,
        thermal_pause_seconds=thermal_pause_seconds,
    )


def _build_embedding_index_with_encoder(
    *,
    rows: Sequence[tuple[object, str]],
    embeddings_path: Path,
    index_path: Path,
    encoder: object,
    embedding_dimension: int,
    embedding_batch_size: int,
    thermal_pause_seconds: float,
) -> tuple[int, int]:
    """Encode and persist one matrix/index pair with an already-loaded encoder."""
    import hnswlib

    ids = [row[0] for row in rows]
    texts = [row[1] for row in rows]

    chunks: list[np.ndarray] = []
    for start in range(0, len(texts), embedding_batch_size):
        stop = min(start + embedding_batch_size, len(texts))
        encode = getattr(encoder, "encode", None)
        if not callable(encode):
            raise ValueError("encoder does not expose a callable encode method")
        encoded = encode(
            texts[start:stop],
            batch_size=min(embedding_batch_size, stop - start),
            show_progress_bar=False,
            normalize_embeddings=True,
        )
        chunks.append(np.asarray(encoded).astype(np.float32))
        pause_between_batches(thermal_pause_seconds)

    embeddings = np.vstack(chunks)
    dim = embeddings.shape[1] if embeddings.size else embedding_dimension

    index = hnswlib.Index(space="cosine", dim=dim)
    index.init_index(max_elements=len(embeddings), ef_construction=200, M=16)
    index.add_items(embeddings, np.arange(len(ids)))

    # Persist the large, independently readable matrix before asking the native
    # index to serialize.  A failed native write therefore still leaves only
    # staging bytes; the caller can discard them without touching the selected
    # generation.
    np.savez(str(embeddings_path), ids=np.array(ids, dtype=object), vectors=embeddings)
    index.save_index(str(index_path))
    return len(ids), int(dim)


def build_embedding_generation(
    *,
    rows: Sequence[tuple[object, str]],
    index_dir: Path,
    embedding_model: str,
    embedding_device: str,
    embedding_dimension: int = 1024,
    embedding_batch_size: int = 32,
    thermal_pause_seconds: float = 0.0,
    basis_kind: str = "embedding",
    projection_rule_version: str = "policyos.embedding_projection.v1",
    encoder: object | None = None,
    legacy_embeddings_path: Path | None = None,
    legacy_index_path: Path | None = None,
) -> tuple[int, int]:
    """Build, validate, and atomically select one immutable embedding generation.

    The selector is the only authoritative pointer after this function returns.
    Existing flat files are copied only as a compatibility projection and are
    never used when a selector is present. A failure before selection leaves
    the previous selector intact. If a compatibility copy fails after selection,
    ``EmbeddingCompatibilityProjectionError`` identifies the already-selected
    generation and failed target; the flat files may be inconsistent.
    When ``encoder`` is supplied, this function derives its identity from that
    same object and uses it to produce the generation vectors.
    """
    normalized_rows = _normalize_rows(rows)
    encoder_identity: GenerationIdentity | None = None
    if normalized_rows:
        if encoder is None:
            from sentence_transformers import SentenceTransformer

            encoder = SentenceTransformer(embedding_model, device=embedding_device)
        try:
            encoder_identity = derive_encoder_identity(encoder)
        except (
            AttributeError,
            ImportError,
            OSError,
            OverflowError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            # Keep candidate production available for compatible custom encoders.
            # The explicit "unbound" rule identity cannot match a query encoder's
            # content identity, so it cannot authorize vector reuse or admission.
            encoder_identity = None

    def _stage(staging: Path) -> tuple[int, int]:
        if normalized_rows:
            if encoder is None:
                raise RuntimeError("non-empty generation has no loaded encoder")
            return _build_embedding_index_with_encoder(
                rows=normalized_rows,
                embeddings_path=staging / "embeddings.npz",
                index_path=staging / "index.hnsw",
                encoder=encoder,
                embedding_dimension=embedding_dimension,
                embedding_batch_size=embedding_batch_size,
                thermal_pause_seconds=thermal_pause_seconds,
            )
        dimension = int(embedding_dimension)
        np.savez(
            str(staging / "embeddings.npz"),
            ids=np.array([], dtype=object),
            vectors=np.empty((0, dimension), dtype=np.float32),
        )
        return 0, dimension

    return _publish_embedding_generation(
        normalized_rows=normalized_rows,
        index_dir=index_dir,
        embedding_model=embedding_model,
        embedding_device=embedding_device,
        encoder_identity=encoder_identity,
        basis_kind=basis_kind,
        projection_rule_version=projection_rule_version,
        legacy_embeddings_path=legacy_embeddings_path,
        legacy_index_path=legacy_index_path,
        stage_builder=_stage,
    )


def _build_embedding_generation_from_vectors(
    *,
    rows: Sequence[tuple[object, str]],
    vectors: np.ndarray,
    index_dir: Path,
    embedding_model: str,
    embedding_device: str,
    embedding_dimension: int,
    basis_kind: str,
    projection_rule_version: str,
    encoder: object | None = None,
    encoder_identity: GenerationIdentity | None = None,
    include_live_model_state: bool = False,
    require_zero_copy_identity: bool = False,
    legacy_embeddings_path: Path | None = None,
    legacy_index_path: Path | None = None,
) -> tuple[int, int]:
    """Publish a complete generation from validated, precomputed vectors.

    This internal seam exists for domain builders that can prove record-level
    reuse before publication.  The public publisher remains the sole owner of
    staging, inventory, basis, selector, and compatibility-file publication.
    """
    normalized_rows = _normalize_rows(rows)
    if require_zero_copy_identity and not include_live_model_state:
        raise ValueError("zero-copy identity requires the live model state profile")
    if encoder is None:
        if encoder_identity is not None:
            raise ValueError("encoder identity requires the live encoder object")
    else:
        try:
            derived_identity = derive_encoder_identity(
                encoder,
                include_live_model_state=include_live_model_state,
                require_zero_copy=require_zero_copy_identity,
            )
        except (
            AttributeError,
            ImportError,
            OSError,
            OverflowError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            if encoder_identity is not None:
                raise ValueError(
                    "encoder identity cannot be verified against the live encoder"
                ) from exc
            derived_identity = None
        if encoder_identity is not None and encoder_identity != derived_identity:
            raise ValueError("encoder identity does not match the live encoder")
        encoder_identity = derived_identity
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.ndim != 2:
        raise ValueError("precomputed embedding vectors must be two-dimensional")
    if matrix.shape != (len(normalized_rows), int(embedding_dimension)):
        raise ValueError("precomputed embedding vectors do not match rows or dimension")
    if not np.isfinite(matrix).all():
        raise ValueError("precomputed embedding vectors must be finite")

    def _stage(staging: Path) -> tuple[int, int]:
        if not normalized_rows:
            np.savez(
                str(staging / "embeddings.npz"),
                ids=np.array([], dtype=object),
                vectors=matrix,
            )
            return 0, int(embedding_dimension)

        import hnswlib

        index = hnswlib.Index(space="cosine", dim=int(embedding_dimension))
        index.init_index(max_elements=len(normalized_rows), ef_construction=200, M=16)
        index.add_items(matrix, np.arange(len(normalized_rows)))
        np.savez(
            str(staging / "embeddings.npz"),
            ids=np.array([identifier for identifier, _ in normalized_rows], dtype=object),
            vectors=matrix,
        )
        index.save_index(str(staging / "index.hnsw"))
        return len(normalized_rows), int(embedding_dimension)

    return _publish_embedding_generation(
        normalized_rows=normalized_rows,
        index_dir=index_dir,
        embedding_model=embedding_model,
        embedding_device=embedding_device,
        encoder_identity=encoder_identity,
        basis_kind=basis_kind,
        projection_rule_version=projection_rule_version,
        legacy_embeddings_path=legacy_embeddings_path,
        legacy_index_path=legacy_index_path,
        stage_builder=_stage,
    )


def _publish_embedding_generation(
    *,
    normalized_rows: list[tuple[str, str]],
    index_dir: Path,
    embedding_model: str,
    embedding_device: str,
    encoder_identity: GenerationIdentity | None,
    basis_kind: str,
    projection_rule_version: str,
    legacy_embeddings_path: Path | None,
    legacy_index_path: Path | None,
    stage_builder: Callable[[Path], tuple[int, int]],
) -> tuple[int, int]:
    """Run the shared EMB-02 staged publication for one complete membership."""
    index_dir.mkdir(parents=True, exist_ok=True)
    generation_root = index_dir / GENERATION_ROOT_DIRNAME
    generation_root.mkdir(parents=True, exist_ok=True)
    generation_id = uuid.uuid4().hex
    staging: Path | None = Path(tempfile.mkdtemp(prefix=f".{generation_id}-", dir=generation_root))
    final_dir = generation_root / generation_id
    try:
        if staging is None:
            raise RuntimeError("embedding generation staging was committed too early")
        count, dimension = stage_builder(staging)
        actual_ids, actual_dimension = _read_embedding_matrix(
            staging / "embeddings.npz", require_sorted=True
        )
        if actual_ids != tuple(identifier for identifier, _ in normalized_rows):
            raise ValueError("embedding matrix IDs differ from canonical input order")
        if len(actual_ids) != count or actual_dimension != int(dimension):
            raise ValueError("embedding matrix shape differs from the build result")

        status: Literal["complete", "empty_generation"] = (
            "complete" if count else "empty_generation"
        )
        generator_rule_version = _generator_rule_version(
            projection_rule_version=projection_rule_version,
            embedding_model=embedding_model,
            embedding_device=embedding_device,
            embedding_dimension=actual_dimension,
            encoder_identity=encoder_identity,
        )
        if normalized_rows:
            basis = build_generation_basis(
                basis_kind=basis_kind,
                generator_rule_version=generator_rule_version,
                members=[
                    (identifier, text.encode("utf-8")) for identifier, text in normalized_rows
                ],
            ).to_dict()
        else:
            basis = _empty_generation_basis(
                basis_kind=basis_kind,
                generator_rule_version=generator_rule_version,
            )

        atomic_write_json(staging / "ids.json", list(actual_ids))
        atomic_write_json(staging / "basis.json", basis)
        files = {
            "embeddings": _file_record(staging / "embeddings.npz"),
            "ids": _file_record(staging / "ids.json"),
            "basis": _file_record(staging / "basis.json"),
        }
        if status == "complete":
            files["index"] = _file_record(staging / "index.hnsw")
        inventory: dict[str, object] = {
            "schema_version": GENERATION_INVENTORY_SCHEMA_VERSION,
            "generation_id": generation_id,
            "status": status,
            "embedding_model": embedding_model,
            "embedding_device": embedding_device,
            "embedding_dimension": actual_dimension,
            "count": count,
            "ids": list(actual_ids),
            "basis": basis,
            "files": files,
        }
        atomic_write_json(staging / "inventory.json", inventory)
        _validate_generation_directory(
            generation_dir=staging,
            inventory=inventory,
            expected_generation_id=generation_id,
        )

        atomic_commit_path(staging, final_dir)
        staging = None
        inventory_path = final_dir / "inventory.json"
        selector = {
            "schema_version": GENERATION_SELECTOR_SCHEMA_VERSION,
            "generation_id": generation_id,
            "status": status,
            "inventory": f"{GENERATION_ROOT_DIRNAME}/{generation_id}/inventory.json",
            "inventory_sha256": sha256_file(inventory_path),
        }

        atomic_write_json(index_dir / GENERATION_SELECTOR_FILENAME, selector)
        if status == "complete":
            for source, target in (
                (final_dir / "embeddings.npz", legacy_embeddings_path),
                (final_dir / "index.hnsw", legacy_index_path),
            ):
                if target is not None:
                    try:
                        _atomic_copy_file(source, target)
                    except OSError as exc:
                        raise EmbeddingCompatibilityProjectionError(
                            generation_id, target, exc
                        ) from exc
        return count, actual_dimension
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging)


def resolve_embedding_generation(
    index_dir: Path,
    *,
    legacy_embeddings_path: Path | None = None,
    legacy_index_path: Path | None = None,
) -> EmbeddingGenerationRef | None:
    """Resolve a selected generation or, only without a selector, legacy files.

    A present but malformed selector fails closed.  It must never silently fall
    back to a stale flat pair, because that would make a failed/empty generation
    appear current to readers and publishers.
    """
    index_dir = Path(index_dir)
    selector_path = index_dir / GENERATION_SELECTOR_FILENAME
    if selector_path.exists():
        try:
            selector = _read_json_object(selector_path)
            return _resolve_selected_generation(index_dir, selector_path, selector)
        except (
            OSError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            IndexError,
            json.JSONDecodeError,
        ):
            return None

    if legacy_embeddings_path is None or legacy_index_path is None:
        return None
    if not legacy_embeddings_path.is_file() or not legacy_index_path.is_file():
        return None
    try:
        ids, dimension = _read_embedding_matrix(legacy_embeddings_path)
    except (OSError, TypeError, ValueError, KeyError, json.JSONDecodeError):
        return None
    return EmbeddingGenerationRef(
        generation_id="legacy-flat",
        status="legacy",
        root_dir=index_dir,
        embeddings_path=legacy_embeddings_path,
        index_path=legacy_index_path,
        ids_path=None,
        basis_path=None,
        inventory_path=None,
        selector_path=None,
        ids=ids,
        dimension=dimension,
        inventory={},
        selected=False,
    )


def embedding_generation_manifest(
    index_dir: Path,
    *,
    legacy_embeddings_path: Path | None = None,
    legacy_index_path: Path | None = None,
) -> tuple[dict[str, object], tuple[Path, ...]] | None:
    """Return publish metadata and authoritative files for one index directory."""
    selector_path = Path(index_dir) / GENERATION_SELECTOR_FILENAME
    selected = selector_path.exists()
    reference = resolve_embedding_generation(
        Path(index_dir),
        legacy_embeddings_path=legacy_embeddings_path,
        legacy_index_path=legacy_index_path,
    )
    if selected and reference is None:
        raise ValueError("embedding generation selector is invalid or incomplete")
    if reference is None:
        return None

    if reference.selected:
        if reference.inventory_path is None:
            raise ValueError("selected embedding generation has no inventory")
        files_value = reference.inventory.get("files")
        files = cast("Mapping[str, object]", files_value)
        artifact_paths = [selector_path, reference.inventory_path]
        for raw_spec in files.values():
            spec = cast("Mapping[str, object]", raw_spec)
            artifact_paths.append(reference.root_dir / str(spec["path"]))
    else:
        artifact_paths = [
            path
            for path in (legacy_embeddings_path, legacy_index_path)
            if path is not None and path.exists()
        ]

    basis = reference.inventory.get("basis")
    basis_digest = basis.get("basis_digest") if isinstance(basis, dict) else ""
    encoder_identity = _encoder_identity_from_basis(basis)
    metadata = {
        "generation_id": reference.generation_id,
        "status": reference.status,
        "selector": str(reference.selector_path) if reference.selector_path else "",
        "inventory": str(reference.inventory_path) if reference.inventory_path else "",
        "basis_digest": str(basis_digest or ""),
        "count": len(reference.ids),
        "embedding_dimension": reference.dimension,
        "embedding_model": str(reference.inventory.get("embedding_model") or ""),
        "encoder_identity": encoder_identity,
    }
    return metadata, tuple(dict.fromkeys(artifact_paths))


def _embedding_generation_input_paths(
    index_dir: Path, *, legacy_embeddings_path: Path, legacy_index_path: Path
) -> tuple[Path, ...]:
    """Locate selected inputs for invalidation without admitting their contents."""
    selector_path = index_dir / GENERATION_SELECTOR_FILENAME
    if not selector_path.exists() and not selector_path.is_symlink():
        return selector_path, legacy_embeddings_path, legacy_index_path

    paths = [selector_path]
    try:
        inventory_ref = _read_json_object(selector_path).get("inventory")
        if not isinstance(inventory_ref, str) or Path(inventory_ref).is_absolute():
            return tuple(paths)
        inventory_path = _safe_child(index_dir, inventory_ref)
        paths.append(inventory_path)
        files = _read_json_object(inventory_path).get("files")
        if isinstance(files, Mapping):
            for record in files.values():
                raw_path = record.get("path") if isinstance(record, Mapping) else None
                if isinstance(raw_path, str) and not Path(raw_path).is_absolute():
                    try:
                        paths.append(_safe_child(inventory_path.parent, raw_path))
                    except (RuntimeError, ValueError):
                        continue
    except (OSError, RuntimeError, ValueError):
        pass
    return tuple(dict.fromkeys(paths))


def _normalize_rows(rows: Sequence[tuple[object, str]]) -> list[tuple[str, str]]:
    normalized: list[tuple[str, str]] = []
    seen: set[str] = set()
    for identifier, text in rows:
        normalized_id = str(identifier)
        if not normalized_id:
            raise ValueError("embedding identifiers must be non-empty")
        if normalized_id in seen:
            raise ValueError(f"embedding identifiers must be unique: {normalized_id}")
        seen.add(normalized_id)
        normalized.append((normalized_id, str(text)))
    return sorted(normalized, key=lambda row: row[0])


def _generator_rule_version(
    *,
    projection_rule_version: str,
    embedding_model: str,
    embedding_device: str,
    embedding_dimension: int,
    encoder_identity: GenerationIdentity | None = None,
) -> str:
    encoder_content = (
        encoder_identity.content_identity if encoder_identity is not None else "unbound"
    )
    return (
        f"{projection_rule_version}|model={embedding_model}|device={embedding_device}"
        f"|dimension={embedding_dimension}|encoder={encoder_content}"
    )


def legal_embedding_generator_rule_version(
    *,
    projection_rule_version: str,
    embedding_model: str,
    embedding_device: str,
    embedding_dimension: int,
    encoder_identity: GenerationIdentity,
) -> str:
    """Return the shared generation rule for a bound Legal encoder profile.

    This public read-side helper delegates to the canonical kernel rule builder
    so producer and consumer expectations use the same serialization.

    Args:
        projection_rule_version: The canonical Legal text projection version.
        embedding_model: The effective model reference in the generation intent.
        embedding_device: The effective device in the generation intent.
        embedding_dimension: The expected vector dimension.
        encoder_identity: Identity recomputed from the loaded encoder assets.

    Returns:
        The exact rule version persisted in the generation basis.
    """
    return _generator_rule_version(
        projection_rule_version=projection_rule_version,
        embedding_model=embedding_model,
        embedding_device=embedding_device,
        embedding_dimension=embedding_dimension,
        encoder_identity=encoder_identity,
    )


def embedding_generation_matches_encoder(
    generation: EmbeddingGenerationRef | None,
    *,
    encoder: object,
    basis_kind: str,
    projection_rule_version: str,
    embedding_model: str,
    embedding_device: str,
    embedding_dimension: int,
) -> bool:
    """Check a selected generation against live encoder assets and intent.

    The encoder identity is recomputed from the supplied live object. Legacy,
    empty, unselected, malformed, or unsupported generations fail closed. This
    is a compatibility check and does not attest executable ``encode``
    behavior beyond the documented asset identity boundary.

    Args:
        generation: The selected generation resolved from the artifact store.
        encoder: The live encoder expected to produce query vectors.
        basis_kind: The expected domain generation-basis kind.
        projection_rule_version: The expected text projection rule.
        embedding_model: The effective configured model reference.
        embedding_device: The effective configured encoder device.
        embedding_dimension: The expected vector dimension.

    Returns:
        Whether the selected complete generation matches this profile.
    """
    if (
        generation is None
        or not generation.selected
        or generation.status != "complete"
        or generation.dimension != embedding_dimension
    ):
        return False
    if generation.inventory.get("embedding_model") != embedding_model:
        return False
    basis = generation.inventory.get("basis")
    if not isinstance(basis, Mapping) or basis.get("basis_kind") != basis_kind:
        return False
    try:
        encoder_identity = derive_encoder_identity(encoder)
    except (
        AttributeError,
        ImportError,
        OSError,
        OverflowError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        return False
    expected_rule = _generator_rule_version(
        projection_rule_version=projection_rule_version,
        embedding_model=embedding_model,
        embedding_device=embedding_device,
        embedding_dimension=embedding_dimension,
        encoder_identity=encoder_identity,
    )
    return basis.get("generator_rule_version") == expected_rule


def _encoder_identity_from_basis(basis: object) -> str | None:
    """Project the encoder identity suffix from persisted generator metadata."""
    if not isinstance(basis, Mapping):
        return None
    rule_version = basis.get("generator_rule_version")
    marker = "|encoder="
    if not isinstance(rule_version, str) or marker not in rule_version:
        return None
    return rule_version.rsplit(marker, 1)[1]


def derive_encoder_identity(
    encoder: object,
    *,
    include_live_model_state: bool = False,
    require_zero_copy: bool = False,
) -> GenerationIdentity:
    """Derive a candidate content identity from live encoder assets.

    The default mode retains the existing state-dictionary identity for generic
    producers. ``include_live_model_state`` explicitly measures named parameters,
    buffers (including non-persistent buffers), module configuration/training
    state, and tokenizer material. ``require_zero_copy`` is available only in
    that mode and accepts only dense, contiguous CPU ``torch.Tensor`` values or
    C-contiguous NumPy arrays. Other array-like values are refused without
    materialization; accepted bytes stream from a view of the original storage.
    This identity does not attest arbitrary replacement behavior for ``encode``;
    controlled admission also requires an owner-issued runtime handle.

    Args:
        encoder: The loaded encoder whose assets produced the vectors.
        include_live_model_state: Whether to use the strict live parameter/buffer
            state instead of the compatibility state-dictionary profile.
        require_zero_copy: Whether unrecognized or unsupported storage must be
            refused without conversion.

    Returns:
        A typed SHA-256 identity derived from the encoder's loaded assets.

    Raises:
        ValueError: If the encoder does not expose complete, supported assets.
    """
    state_entries: list[tuple[str, str, object]] = []
    if include_live_model_state:
        parameter_method = getattr(encoder, "named_parameters", None)
        buffer_method = getattr(encoder, "named_buffers", None)
        if not callable(parameter_method) or not callable(buffer_method):
            raise ValueError("live model identity requires named parameters and buffers")
        try:
            for kind, method in (
                ("parameter", parameter_method),
                ("buffer", buffer_method),
            ):
                entries = method()
                for entry in entries:
                    if (
                        not isinstance(entry, tuple)
                        or len(entry) != 2
                        or not isinstance(entry[0], str)
                    ):
                        raise ValueError("encoder named state is malformed")
                    state_entries.append((kind, entry[0], entry[1]))
        except (AttributeError, RuntimeError, TypeError) as exc:
            raise ValueError("encoder named state is unavailable") from exc
        if not state_entries:
            raise ValueError("encoder named parameters and buffers are empty")
    else:
        if require_zero_copy:
            raise ValueError("zero-copy identity requires live model state")
        state_dict_method = getattr(encoder, "state_dict", None)
        if not callable(state_dict_method):
            raise ValueError("encoder does not expose a state dictionary")
        state_dict = state_dict_method()
        if not isinstance(state_dict, Mapping) or not state_dict:
            raise ValueError("encoder state dictionary is empty or malformed")
        state_entries = [("state", str(name), value) for name, value in state_dict.items()]

    digest = hashlib.sha256()
    for kind, name, value in sorted(state_entries, key=lambda item: (item[0], item[1])):
        raw, dtype, shape = _tensor_bytes(value, require_zero_copy=require_zero_copy)
        if include_live_model_state:
            _hash_frame(digest, kind.encode("utf-8"))
        _hash_frame(digest, name.encode("utf-8"))
        _hash_frame(digest, dtype.encode("utf-8"))
        _hash_frame(digest, _canonical_json(list(shape)))
        _hash_frame(digest, raw)

    modules_method = getattr(encoder, "modules", None)
    modules = list(modules_method()) if callable(modules_method) else [encoder]
    module_config: list[dict[str, object]] = []
    tokenizers: list[tuple[str, object, object]] = []
    for module_index, module in enumerate(modules):
        module_record = {
            "class": f"{type(module).__module__}.{type(module).__qualname__}",
            "config": _module_config(module),
        }
        if include_live_model_state:
            module_record["training"] = _jsonable(getattr(module, "training", None))
        module_config.append(module_record)
        tokenizer = getattr(module, "tokenizer", None)
        if tokenizer is not None:
            tokenizers.append((str(module_index), tokenizer, module))
    direct_tokenizer = getattr(encoder, "tokenizer", None)
    if direct_tokenizer is not None and all(
        direct_tokenizer is not existing for _index, existing, _module in tokenizers
    ):
        tokenizers.append(("direct", direct_tokenizer, encoder))
    if not tokenizers:
        raise ValueError("encoder does not expose its tokenizer assets")

    tokenizer_material: list[dict[str, object]] = []
    for name, tokenizer, owner_module in tokenizers:
        vocab_method = getattr(tokenizer, "get_vocab", None)
        vocabulary = vocab_method() if callable(vocab_method) else None
        if not isinstance(vocabulary, Mapping) or not vocabulary:
            raise ValueError("encoder tokenizer vocabulary is unavailable")
        backend = getattr(tokenizer, "backend_tokenizer", None)
        if backend is None:
            backend_json = None
        else:
            backend_to_str = getattr(backend, "to_str", None)
            if not callable(backend_to_str):
                raise ValueError("encoder tokenizer backend JSON is unavailable")
            try:
                backend_json = backend_to_str()
            except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                raise ValueError("encoder tokenizer backend JSON is unavailable") from exc
            if not isinstance(backend_json, str):
                raise ValueError("encoder tokenizer backend JSON is malformed")
            backend_json = _normalize_backend_request_state(
                backend,
                backend_json,
                expected=_tokenizer_request_state(tokenizer, owner_module),
            )
        sentencepiece = getattr(tokenizer, "sp_model", None)
        sentencepiece_bytes = None
        if callable(getattr(sentencepiece, "serialized_model_proto", None)):
            sentencepiece_bytes = sentencepiece.serialized_model_proto().hex()
        tokenizer_material.append(
            {
                "name": name,
                "class": f"{type(tokenizer).__module__}.{type(tokenizer).__qualname__}",
                "vocabulary": sorted(
                    (str(token), int(index)) for token, index in vocabulary.items()
                ),
                "special_tokens": _jsonable(getattr(tokenizer, "special_tokens_map", {})),
                "settings": _tokenizer_settings(tokenizer),
                "added_vocabulary": _jsonable(getattr(tokenizer, "get_added_vocab", lambda: {})()),
                "backend": backend_json,
                "sentencepiece": sentencepiece_bytes,
            }
        )
    _hash_frame(digest, _canonical_json(module_config))
    _hash_frame(digest, _canonical_json(tokenizer_material))
    return GenerationIdentity(content_identity=f"sha256:{digest.hexdigest()}")


def _tokenizer_request_state(
    tokenizer: object,
    owner_module: object,
) -> dict[str, dict[str, object]] | None:
    """Describe the fast-tokenizer API state produced by the shared encode call."""
    padding_side = getattr(tokenizer, "padding_side", None)
    truncation_side = getattr(tokenizer, "truncation_side", None)
    pad_token = getattr(tokenizer, "pad_token", None)
    pad_token_id = getattr(tokenizer, "pad_token_id", None)
    pad_token_type_id = getattr(tokenizer, "pad_token_type_id", None)
    max_length = getattr(owner_module, "max_seq_length", None)
    if (
        not isinstance(padding_side, str)
        or padding_side not in {"left", "right"}
        or not isinstance(truncation_side, str)
        or truncation_side not in {"left", "right"}
        or not isinstance(pad_token, str)
        or type(pad_token_id) is not int
        or type(pad_token_type_id) is not int
        or type(max_length) is not int
        or max_length <= 0
    ):
        return None
    return {
        "padding": {
            "direction": padding_side,
            "length": None,
            "pad_id": pad_token_id,
            "pad_to_multiple_of": None,
            "pad_token": pad_token,
            "pad_type_id": pad_token_type_id,
        },
        "truncation": {
            "direction": truncation_side,
            "max_length": max_length,
            "strategy": "longest_first",
            "stride": 0,
        },
    }


def _normalize_backend_request_state(
    backend: object,
    backend_json: str,
    *,
    expected: dict[str, dict[str, object]] | None,
) -> str:
    """Normalize only verified encode-call state using the tokenizer backend API."""

    def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        value: dict[str, object] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("tokenizer backend JSON contains duplicate keys")
            value[key] = item
        return value

    def _reject_constant(value: str) -> object:
        raise ValueError(f"tokenizer backend JSON contains invalid constant: {value}")

    def _parse(raw: str) -> dict[str, object]:
        try:
            parsed = json.loads(
                raw,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("encoder tokenizer backend JSON is malformed") from exc
        if not isinstance(parsed, dict):
            raise ValueError("encoder tokenizer backend JSON must be an object")
        return parsed

    def _matches(actual: object, wanted: object) -> bool:
        try:
            return _canonical_json(_jsonable(actual)) == _canonical_json(wanted)
        except (TypeError, ValueError):
            return False

    _parse(backend_json)
    if expected is None:
        return backend_json
    try:
        api_state = {name: getattr(backend, name) for name in ("padding", "truncation")}
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return backend_json
    if not all(_matches(api_state[name], value) for name, value in expected.items()):
        return backend_json

    # The backend API exposes request settings in its native property shape;
    # serialized field spelling varies by tokenizers version. Round-trip the
    # serialized object and compare API properties before normalizing a clone.
    from_str = getattr(type(backend), "from_str", None)
    if not callable(from_str):
        return backend_json
    try:
        clone = from_str(backend_json)
        clone_state = {name: getattr(clone, name) for name in ("padding", "truncation")}
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("encoder tokenizer backend JSON cannot be reconstructed") from exc
    if not all(_matches(clone_state[name], api_state[name]) for name in api_state):
        return backend_json

    no_padding = getattr(clone, "no_padding", None)
    no_truncation = getattr(clone, "no_truncation", None)
    to_str = getattr(clone, "to_str", None)
    if not callable(no_padding) or not callable(no_truncation) or not callable(to_str):
        return backend_json
    try:
        no_padding()
        no_truncation()
        normalized = to_str()
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("encoder tokenizer backend request state cannot be normalized") from exc
    if not isinstance(normalized, str):
        raise ValueError("encoder tokenizer backend JSON is malformed")
    _parse(normalized)
    return normalized


def _tensor_bytes(
    value: object, *, require_zero_copy: bool = False
) -> tuple[bytes | memoryview, str, tuple[int, ...]]:
    if require_zero_copy and isinstance(value, np.ndarray):
        numpy_value = value
        dtype = str(numpy_value.dtype)
        shape = tuple(int(item) for item in numpy_value.shape)
    elif require_zero_copy:
        try:
            import torch
        except ImportError as exc:
            raise ValueError(
                "zero-copy identity requires a CPU torch tensor or NumPy array"
            ) from exc
        if not isinstance(value, torch.Tensor):
            raise ValueError("zero-copy identity requires a CPU torch tensor or NumPy array")
        tensor = value.detach()
        device = getattr(tensor, "device", None)
        layout = str(getattr(tensor, "layout", ""))
        is_contiguous = getattr(tensor, "is_contiguous", None)
        if (
            getattr(device, "type", None) != "cpu"
            or layout != "torch.strided"
            or not callable(is_contiguous)
            or not is_contiguous()
        ):
            raise ValueError("zero-copy identity requires contiguous dense CPU tensors")
        dtype = str(tensor.dtype)
        shape = tuple(int(item) for item in tensor.shape)
        try:
            numpy_value = tensor.view(torch.uint8).numpy()
        except (TypeError, RuntimeError) as exc:
            raise ValueError("zero-copy tensor byte view is unavailable") from exc
    else:
        detach = getattr(value, "detach", None)
        if callable(detach):
            tensor = detach().cpu().contiguous()
            dtype = str(getattr(tensor, "dtype", ""))
            shape_value = getattr(tensor, "shape", ())
            shape = tuple(int(item) for item in shape_value)
            view = getattr(tensor, "view", None)
            if callable(view):
                with suppress(ImportError, TypeError, RuntimeError):
                    tensor = view(__import__("torch").uint8)
            numpy_value = tensor.numpy()
        else:
            numpy_value = np.asarray(value)
            dtype = str(numpy_value.dtype)
            shape = tuple(int(item) for item in numpy_value.shape)
    if not hasattr(numpy_value, "tobytes") or numpy_value.dtype.hasobject:
        raise ValueError("encoder state dictionary contains an unsupported tensor")
    if require_zero_copy:
        if not numpy_value.flags.c_contiguous:
            raise ValueError("zero-copy identity requires contiguous tensor bytes")
        try:
            return memoryview(numpy_value).cast("B"), dtype, shape
        except (TypeError, ValueError) as exc:
            raise ValueError("zero-copy tensor byte view is unavailable") from exc
    return numpy_value.tobytes(order="C"), dtype, shape


def _module_config(module: object) -> object:
    module_config_method = getattr(module, "get_config_dict", None)
    if callable(module_config_method):
        config_value = module_config_method()
    else:
        config = getattr(module, "config", None)
        to_dict = getattr(config, "to_dict", None)
        config_value = to_dict() if callable(to_dict) else config
    projection_fields = (
        "pooling_mode_cls_token",
        "pooling_mode_mean_tokens",
        "pooling_mode_max_tokens",
        "pooling_mode_mean_sqrt_len_tokens",
        "pooling_mode_weightedmean_tokens",
        "pooling_mode_lasttoken",
        "max_seq_length",
        "do_lower_case",
        "normalize_embeddings",
    )
    return {
        "config": _jsonable(config_value) if config_value is not None else {},
        "projection": {
            name: _jsonable(getattr(module, name))
            for name in projection_fields
            if hasattr(module, name)
        },
    }


def _tokenizer_settings(tokenizer: object) -> dict[str, object]:
    """Capture tokenizer behavior settings without binding cache locations."""
    settings: dict[str, object] = {}
    for name in (
        "model_max_length",
        "padding_side",
        "truncation_side",
        "clean_up_tokenization_spaces",
        "model_input_names",
        "do_lower_case",
        "add_prefix_space",
        "strip_accents",
        "tokenize_chinese_chars",
    ):
        if hasattr(tokenizer, name):
            settings[name] = _jsonable(getattr(tokenizer, name))
    init_kwargs = getattr(tokenizer, "init_kwargs", None)
    if isinstance(init_kwargs, Mapping):
        settings["init_kwargs"] = {
            str(key): _jsonable(value)
            for key, value in init_kwargs.items()
            if not str(key).endswith(("_file", "_path"))
            and str(key) not in {"name_or_path", "_name_or_path"}
        }
    return settings


def _jsonable(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, set):
        return sorted((_jsonable(item) for item in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "item") and callable(value.item):
        return _jsonable(value.item())
    if isinstance(value, Path):
        return str(value)
    if isinstance(getattr(value, "content", None), str):
        return {
            "content": value.content,
            "lstrip": bool(getattr(value, "lstrip", False)),
            "rstrip": bool(getattr(value, "rstrip", False)),
            "normalized": bool(getattr(value, "normalized", False)),
            "special": bool(getattr(value, "special", False)),
        }
    raise ValueError(f"encoder configuration contains unsupported value: {type(value)!r}")


def _hash_frame(digest: hashlib._Hash, raw: bytes | memoryview) -> None:
    digest.update(len(raw).to_bytes(8, "big"))
    digest.update(raw)


def hnsw_index_matches_vectors(index: object, matrix: np.ndarray) -> bool:
    """Check that an HNSW index labels and stores the supplied vector matrix.

    This is a compatibility check over the loaded native index. It does not
    establish the provenance or authority of the vectors themselves.

    Args:
        index: A loaded HNSW index exposing count, label and item accessors.
        matrix: The expected finite, two-dimensional vector matrix.

    Returns:
        Whether index labels cover every matrix row and stored vectors match.
    """
    try:
        vectors = np.asarray(matrix, dtype=np.float32)
    except (TypeError, ValueError, OverflowError):
        return False
    if vectors.ndim != 2 or not vectors.shape[0] or not np.isfinite(vectors).all():
        return False
    try:
        if int(index.get_current_count()) != vectors.shape[0]:
            return False
        labels = tuple(int(value) for value in index.get_ids_list())
        if set(labels) != set(range(vectors.shape[0])):
            return False
        stored = np.asarray(index.get_items(np.arange(vectors.shape[0])), dtype=np.float32)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return False
    return stored.shape == vectors.shape and bool(np.allclose(stored, vectors, rtol=0.0, atol=1e-6))


def _load_selected_embedding_index(generation: EmbeddingGenerationRef) -> tuple[Any, list[str]]:
    """Load a selected cosine index only if every native vector binds its matrix."""
    if not generation.selected:
        raise _EmbeddingIndexAdmissionError("selected_generation_unavailable")
    return _load_generation_embedding_index(generation)


def _load_generation_embedding_index(generation: EmbeddingGenerationRef) -> tuple[Any, list[str]]:
    """Admit the matrix/index pair of a validated staged or selected reference."""
    if generation.status != "complete" or generation.index_path is None:
        raise _EmbeddingIndexAdmissionError("selected_generation_unavailable")
    try:
        with np.load(str(generation.embeddings_path), allow_pickle=True) as data:
            ids = [str(identifier) for identifier in data["ids"].tolist()]
            vectors = np.asarray(data["vectors"])
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise _EmbeddingIndexAdmissionError("selected_generation_matrix_mismatch") from exc
    if (
        tuple(ids) != generation.ids
        or not ids
        or vectors.dtype != np.dtype(np.float32)
        or vectors.shape != (len(ids), generation.dimension)
        or not np.isfinite(vectors).all()
    ):
        raise _EmbeddingIndexAdmissionError("selected_generation_matrix_mismatch")
    try:
        import hnswlib
    except ImportError as exc:
        raise _EmbeddingIndexAdmissionError("selected_generation_backend_unavailable") from exc
    try:
        index = hnswlib.Index(space="cosine", dim=generation.dimension)
        index.load_index(str(generation.index_path), max_elements=len(ids))
        index.set_ef(100)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise _EmbeddingIndexAdmissionError("selected_generation_index_unreadable") from exc
    if not hnsw_index_matches_vectors(index, vectors):
        raise _EmbeddingIndexAdmissionError("selected_generation_index_mismatch")
    return index, ids


def _empty_generation_basis(*, basis_kind: str, generator_rule_version: str) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": GENERATION_BASIS_SCHEMA_VERSION,
        "basis_kind": basis_kind,
        "generator_rule_version": generator_rule_version,
        "members": [],
    }
    return {**payload, "basis_digest": f"sha256:{sha256_bytes(_canonical_json(payload))}"}


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _file_record(path: Path) -> dict[str, object]:
    return {
        "path": path.name,
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
    }


def _read_json_object(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected object JSON: {path}")
    return {str(key): item for key, item in value.items()}


def _read_embedding_matrix(
    path: Path, *, require_sorted: bool = False
) -> tuple[tuple[str, ...], int]:
    with np.load(str(path), allow_pickle=True) as payload:
        if "ids" not in payload or "vectors" not in payload:
            raise ValueError("embedding matrix is missing ids or vectors")
        raw_ids = payload["ids"].tolist()
        ids = tuple(str(identifier) for identifier in raw_ids)
        vectors = np.asarray(payload["vectors"])
    if vectors.ndim != 2:
        raise ValueError("embedding vectors must be two-dimensional")
    if vectors.shape[0] != len(ids):
        raise ValueError("embedding vector rows do not match IDs")
    if vectors.shape[1] < 1:
        raise ValueError("embedding dimension must be positive")
    if len(ids) != len(set(ids)):
        raise ValueError("embedding IDs must be unique")
    if require_sorted and ids != tuple(sorted(ids)):
        raise ValueError("embedding IDs must be sorted")
    return ids, int(vectors.shape[1])


def _resolve_selected_generation(
    index_dir: Path,
    selector_path: Path,
    selector: Mapping[str, object],
) -> EmbeddingGenerationRef:
    if selector.get("schema_version") != GENERATION_SELECTOR_SCHEMA_VERSION:
        raise ValueError("unsupported embedding selector schema")
    generation_id = selector.get("generation_id")
    status = selector.get("status")
    inventory_raw = selector.get("inventory")
    inventory_sha256 = selector.get("inventory_sha256")
    if (
        not isinstance(generation_id, str)
        or _GENERATION_ID_PATTERN.fullmatch(generation_id) is None
        or status not in {"complete", "empty_generation"}
        or not isinstance(inventory_raw, str)
        or Path(inventory_raw).is_absolute()
        or not isinstance(inventory_sha256, str)
    ):
        raise ValueError("embedding selector fields are invalid")
    inventory_path = _safe_child(index_dir, inventory_raw)
    if not inventory_path.is_file() or sha256_file(inventory_path) != inventory_sha256:
        raise ValueError("embedding inventory is missing or does not match selector")
    inventory = _read_json_object(inventory_path)
    return _build_selected_reference(
        selector_path=selector_path,
        inventory_path=inventory_path,
        inventory=inventory,
        generation_id=generation_id,
        status=cast("Literal['complete', 'empty_generation']", status),
    )


def _build_selected_reference(
    *,
    selector_path: Path,
    inventory_path: Path,
    inventory: Mapping[str, object],
    generation_id: str,
    status: Literal["complete", "empty_generation"],
    allow_staging: bool = False,
) -> EmbeddingGenerationRef:
    if inventory.get("schema_version") != GENERATION_INVENTORY_SCHEMA_VERSION:
        raise ValueError("unsupported embedding inventory schema")
    if inventory.get("generation_id") != generation_id or inventory.get("status") != status:
        raise ValueError("embedding inventory does not match selector")
    generation_dir = inventory_path.parent
    if generation_dir.name != generation_id and not (
        allow_staging and generation_dir.name.startswith(f".{generation_id}-")
    ):
        raise ValueError("embedding inventory is outside its generation directory")
    try:
        raw_ids = inventory["ids"]
        raw_files = inventory["files"]
        raw_basis = inventory["basis"]
        if (
            not isinstance(raw_ids, list)
            or not isinstance(raw_files, Mapping)
            or not isinstance(raw_basis, Mapping)
        ):
            raise ValueError("embedding inventory collections are invalid")
        ids = tuple(str(identifier) for identifier in raw_ids)
        dimension = int(inventory["embedding_dimension"])
        count = int(inventory["count"])
        files = raw_files
        basis = raw_basis
    except (KeyError, TypeError, ValueError):
        raise ValueError("embedding inventory fields are invalid") from None
    if dimension < 1 or count != len(ids) or ids != tuple(sorted(ids)):
        raise ValueError("embedding inventory IDs or dimension are invalid")
    expected_files = {"embeddings", "ids", "basis"}
    if status == "complete":
        expected_files.add("index")
        if count == 0:
            raise ValueError("complete embedding generation cannot be empty")
    elif count != 0 or "index" in files:
        raise ValueError("empty embedding generation must not publish an index")
    if set(files) != expected_files:
        raise ValueError("embedding inventory file set is incomplete")

    paths: dict[str, Path] = {}
    for name, raw_spec in files.items():
        if not isinstance(raw_spec, Mapping):
            raise ValueError("embedding inventory file descriptor is invalid")
        spec = cast("Mapping[str, object]", raw_spec)
        raw_path = spec.get("path")
        expected_hash = spec.get("sha256")
        expected_size = spec.get("size")
        if (
            not isinstance(raw_path, str)
            or Path(raw_path).is_absolute()
            or not isinstance(expected_hash, str)
            or not isinstance(expected_size, int)
        ):
            raise ValueError("embedding inventory file descriptor is invalid")
        path = _safe_child(generation_dir, raw_path)
        if (
            not path.is_file()
            or path.stat().st_size != expected_size
            or sha256_file(path) != expected_hash
        ):
            raise ValueError(f"embedding generation member is missing or corrupt: {name}")
        paths[name] = path

    matrix_ids, matrix_dimension = _read_embedding_matrix(paths["embeddings"], require_sorted=True)
    if matrix_ids != ids or matrix_dimension != dimension:
        raise ValueError("embedding matrix is not bound to inventory IDs/dimension")
    persisted_ids = json.loads(paths["ids"].read_text(encoding="utf-8"))
    if persisted_ids != list(ids):
        raise ValueError("embedding IDs sidecar is not bound to the matrix")
    persisted_basis = _read_json_object(paths["basis"])
    if dict(persisted_basis) != dict(basis):
        raise ValueError("embedding basis sidecar is not bound to inventory")
    _validate_basis(persisted_basis, ids)
    return EmbeddingGenerationRef(
        generation_id=generation_id,
        status=status,
        root_dir=generation_dir,
        embeddings_path=paths["embeddings"],
        index_path=paths.get("index"),
        ids_path=paths["ids"],
        basis_path=paths["basis"],
        inventory_path=inventory_path,
        selector_path=selector_path,
        ids=ids,
        dimension=dimension,
        inventory=dict(inventory),
        selected=not allow_staging,
    )


def _validate_generation_directory(
    *, generation_dir: Path, inventory: Mapping[str, object], expected_generation_id: str
) -> None:
    inventory_path = generation_dir / "inventory.json"
    persisted_inventory = _read_json_object(inventory_path)
    if _canonical_json(persisted_inventory) != _canonical_json(inventory):
        raise ValueError("persisted embedding inventory differs from staged build")
    generation = _build_selected_reference(
        selector_path=generation_dir.parent.parent / GENERATION_SELECTOR_FILENAME,
        inventory_path=inventory_path,
        inventory=persisted_inventory,
        generation_id=expected_generation_id,
        status=cast("Literal['complete', 'empty_generation']", persisted_inventory["status"]),
        allow_staging=True,
    )
    if generation.status == "complete":
        # Reuse the read-side property before either the immutable directory or
        # selector is committed. Staging never impersonates selected authority.
        _load_generation_embedding_index(generation)


def _validate_basis(basis: Mapping[str, object], ids: tuple[str, ...]) -> None:
    if basis.get("schema_version") != GENERATION_BASIS_SCHEMA_VERSION:
        raise ValueError("embedding basis schema is unsupported")
    members = basis.get("members")
    if not isinstance(members, list):
        raise ValueError("embedding basis members are invalid")
    member_ids: list[str] = []
    for member in members:
        if not isinstance(member, Mapping) or set(member) != {"identifier", "content_identity"}:
            raise ValueError("embedding basis member is invalid")
        identifier = member.get("identifier")
        content_identity = member.get("content_identity")
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("embedding basis identifier is invalid")
        if not isinstance(content_identity, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", content_identity
        ):
            raise ValueError("embedding basis content identity is invalid")
        member_ids.append(identifier)
    if tuple(member_ids) != ids:
        raise ValueError("embedding basis identifiers are not bound to embedding IDs")
    basis_digest = basis.get("basis_digest")
    payload = {key: value for key, value in basis.items() if key != "basis_digest"}
    expected_digest = f"sha256:{sha256_bytes(_canonical_json(payload))}"
    if not isinstance(basis_digest, str) or basis_digest != expected_digest:
        raise ValueError("embedding basis digest is invalid")


def _safe_child(root: Path, raw_path: str) -> Path:
    candidate = (root / raw_path).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        raise ValueError("embedding generation path escapes its root") from None
    return candidate


def _atomic_copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(source, tmp_path)
        atomic_commit_path(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


__all__ = [
    "GENERATION_INVENTORY_SCHEMA_VERSION",
    "GENERATION_ROOT_DIRNAME",
    "GENERATION_SELECTOR_FILENAME",
    "GENERATION_SELECTOR_SCHEMA_VERSION",
    "EmbeddingCompatibilityProjectionError",
    "EmbeddingGenerationRef",
    "GenerationIdentity",
    "build_embedding_generation",
    "build_embedding_index",
    "derive_encoder_identity",
    "embedding_generation_manifest",
    "embedding_generation_matches_encoder",
    "generation_basis_matches_members",
    "hnsw_index_matches_vectors",
    "legal_embedding_generator_rule_version",
    "resolve_embedding_generation",
]
