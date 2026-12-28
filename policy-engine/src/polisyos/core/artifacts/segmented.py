"""Bounded CAS segments with a verified root and owner-supplied context.

This storage mechanism does not establish publication authority. Its caller must
select protected segment kinds and independently authorize the root and context.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import deepcopy
from dataclasses import fields, replace
from itertools import chain
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..canon import CanonSpec, CanonViolation, to_canonical_bytes
from ._integrity_ops import ArtifactIntegrityError
from .manifest import (
    ArtifactManifest,
    ArtifactRef,
    SchemaInfo,
    _canon_info_for_spec,
    input_ref_from_artifact_ref,
)
from .protocol import CoreJSONArtifactBoundedMemberReader
from .write_contract import ArtifactWriteOptions

_ROOT_SCHEMA = "polisyos.core.segmented_artifact.root"
_PAGE_SCHEMA = "polisyos.core.segmented_artifact.index"
_CHUNK_SCHEMA = "polisyos.core.segmented_artifact.segment"


class SegmentedArtifactProfile(BaseModel):
    """Owner-selected limits for one segmented artifact operation.

    Limits bound individual payloads and tree shape; they do not constitute a
    total memory reservation or authorize reading any artifact.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_segment_bytes: int = Field(ge=1)
    max_node_bytes: int = Field(ge=1)
    max_manifest_bytes: int = Field(ge=1)
    fanout: int = Field(ge=2)
    max_depth: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate_page_capacity(self) -> SegmentedArtifactProfile:
        # Every child selector contains at least its 64-character artifact ID.
        if self.fanout > self.max_node_bytes // 64:
            raise ValueError("segmented_artifact_fanout_exceeds_node_capacity")
        return self


class _SegmentedStore(CoreJSONArtifactBoundedMemberReader, Protocol):
    def put_bytes(
        self,
        data: bytes,
        opts: ArtifactWriteOptions,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef: ...


class _SegmentNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    node_type: Literal["segment", "index"]
    ref: ArtifactRef
    byte_size: int = Field(ge=0)
    segment_count: int = Field(ge=1)
    height: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_shape(self) -> _SegmentNode:
        if self.ref.manifest_profile_sha256 is None:
            raise ValueError("segmented_artifact_unqualified_ref")
        if self.node_type == "segment" and (self.height != 0 or self.segment_count != 1):
            raise ValueError("segmented_artifact_segment_shape_invalid")
        if self.node_type == "index" and self.height < 1:
            raise ValueError("segmented_artifact_index_shape_invalid")
        return self


class _SegmentPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.segmented.index.v1"] = "policyos.segmented.index.v1"
    children: tuple[_SegmentNode, ...] = Field(min_length=2)


class SegmentedArtifactMetadata(BaseModel):
    """Bounded root metadata; its context is still a producer assertion."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.segmented.root.v1"] = "policyos.segmented.root.v1"
    context: dict[str, str]
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(ge=0)
    segment_count: int = Field(ge=1)
    root: _SegmentNode

    @model_validator(mode="after")
    def _validate_root(self) -> SegmentedArtifactMetadata:
        if (self.byte_size, self.segment_count) != (self.root.byte_size, self.root.segment_count):
            raise ValueError("segmented_artifact_root_denominator_mismatch")
        return self


class SegmentedArtifactCheckpoint(BaseModel):
    """Consumer-asserted frontier for a resumable, unpublished attempt.

    Logical byte counts cover the acknowledged frontier and can include
    deduplicated objects. Attempt byte counts are durable upper bounds recorded
    before each CAS write; they include retries and do not claim physical
    allocation. ``physical_new_bytes`` remains unknown because CAS deduplication
    and pre-existing shared objects prevent this writer from proving allocation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.segmented.checkpoint.v1"] = "policyos.segmented.checkpoint.v1"
    context: dict[str, str]
    options_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prefix_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    segment_kind: str
    index_kind: str
    segment_bytes: int = Field(ge=1)
    fanout: int = Field(ge=2)
    segment_count: int = Field(ge=0)
    logical_segment_bytes: int = Field(ge=0)
    logical_index_bytes: int = Field(ge=0)
    attempted_segment_bytes: int = Field(default=0, ge=0)
    attempted_index_bytes: int = Field(default=0, ge=0)
    attempted_root_bytes: int = Field(default=0, ge=0)
    physical_new_bytes: Literal["unknown"] = "unknown"
    frontier: tuple[tuple[_SegmentNode, ...], ...]
    completion_provenance: Literal["consumer_asserted"] = "consumer_asserted"


def _validated_profile(profile: SegmentedArtifactProfile) -> SegmentedArtifactProfile:
    if type(profile) is not SegmentedArtifactProfile:
        raise TypeError("segmented_artifact_profile_invalid")
    return SegmentedArtifactProfile.model_validate(profile.model_dump())


def _options_binding(options: ArtifactWriteOptions, ceiling: int) -> str:
    def payload(value: object) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        if isinstance(value, list):
            return [payload(item) for item in value]
        return value

    encoded = json.dumps(
        {field.name: payload(getattr(options, field.name)) for field in fields(options)},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > ceiling:
        raise ArtifactIntegrityError("segmented_artifact_options_limit_exceeded")
    return hashlib.sha256(encoded).hexdigest()


def _bounded_context(context: Mapping[str, str], ceiling: int) -> dict[str, str]:
    if not isinstance(context, Mapping):
        raise TypeError("segmented_artifact_context_invalid")
    result: dict[str, str] = {}
    size = 0
    for key, value in context.items():
        if type(key) is not str or type(value) is not str or not key:
            raise ValueError("segmented_artifact_context_invalid")
        size += len(key) + len(value)
        if size > ceiling:
            raise ValueError("segmented_artifact_context_too_large")
        result[key] = value
    return result


def _encoded_node(value: BaseModel, ceiling: int) -> bytes:
    payload = to_canonical_bytes(value.model_dump(mode="json"), CanonSpec())
    if type(value).model_validate_json(payload) != value:
        raise ArtifactIntegrityError("segmented_artifact_node_encoding_mismatch")
    if len(payload) > ceiling:
        raise ArtifactIntegrityError("segmented_artifact_node_limit_exceeded")
    return payload


def _member_chunks(
    store: _SegmentedStore,
    ref: ArtifactRef,
    *,
    profile: SegmentedArtifactProfile,
    max_bytes: int,
    expected_schema: str,
) -> Iterator[bytes]:
    if type(ref) is not ArtifactRef or ref.manifest_profile_sha256 is None:
        raise ArtifactIntegrityError("segmented_artifact_unqualified_ref")
    ref = ArtifactRef.model_validate(ref.model_dump())
    raw = store.get_raw_manifest_bytes_bounded(ref, max_manifest_bytes=profile.max_manifest_bytes)
    manifest = ArtifactManifest.model_validate_json(raw)
    if (
        manifest.artifact_schema is None
        or manifest.artifact_schema.name != expected_schema
        or manifest.artifact_schema.version != "1"
    ):
        raise ArtifactIntegrityError("segmented_artifact_schema_mismatch")
    expected_manifest = hashlib.sha256(raw).hexdigest()
    with store.open_member_bounded(
        ref,
        "blob",
        max_manifest_bytes=profile.max_manifest_bytes,
        expected_manifest_sha256=expected_manifest,
        max_member_bytes=max_bytes,
    ) as stream:
        while chunk := stream.read(min(max_bytes, profile.max_node_bytes)):
            yield chunk
        if stream.receipt.sha256 != ref.artifact_id.hex:
            raise ArtifactIntegrityError("segmented_artifact_member_hash_mismatch")


def _read_node_bytes(
    store: _SegmentedStore,
    ref: ArtifactRef,
    *,
    profile: SegmentedArtifactProfile,
    schema: str,
) -> bytes:
    payload = bytearray()
    for chunk in _member_chunks(
        store, ref, profile=profile, max_bytes=profile.max_node_bytes, expected_schema=schema
    ):
        payload.extend(chunk)
    return bytes(payload)


def _walk_segments(
    store: _SegmentedStore,
    root: _SegmentNode,
    *,
    profile: SegmentedArtifactProfile,
    segment_kind: str,
    index_kind: str,
    index_tally: list[int] | None = None,
) -> Iterator[bytes]:
    pending = [(root, 0)]
    while pending:
        node, depth = pending.pop()
        if depth > profile.max_depth or node.height > profile.max_depth:
            raise ArtifactIntegrityError("segmented_artifact_depth_exceeded")
        if node.node_type == "segment":
            if node.ref.kind != segment_kind or node.byte_size > profile.max_segment_bytes:
                raise ArtifactIntegrityError("segmented_artifact_segment_mismatch")
            observed = 0
            for chunk in _member_chunks(
                store,
                node.ref,
                profile=profile,
                max_bytes=profile.max_segment_bytes,
                expected_schema=_CHUNK_SCHEMA,
            ):
                observed += len(chunk)
                yield chunk
            if observed != node.byte_size:
                raise ArtifactIntegrityError("segmented_artifact_segment_size_mismatch")
            continue
        if node.ref.kind != index_kind:
            raise ArtifactIntegrityError("segmented_artifact_index_mismatch")
        page_bytes = _read_node_bytes(store, node.ref, profile=profile, schema=_PAGE_SCHEMA)
        if index_tally is not None:
            index_tally[0] += len(page_bytes)
        page = _SegmentPage.model_validate_json(page_bytes)
        if (
            len(page.children) > profile.fanout
            or node.height != 1 + max(child.height for child in page.children)
            or node.byte_size != sum(child.byte_size for child in page.children)
            or node.segment_count != sum(child.segment_count for child in page.children)
        ):
            raise ArtifactIntegrityError("segmented_artifact_index_denominator_mismatch")
        pending.extend((child, depth + 1) for child in reversed(page.children))


def _measure_segments(
    store: _SegmentedStore,
    node: _SegmentNode,
    *,
    profile: SegmentedArtifactProfile,
    segment_kind: str,
    index_kind: str,
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    for chunk in _walk_segments(
        store, node, profile=profile, segment_kind=segment_kind, index_kind=index_kind
    ):
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()


def write_segmented_artifact(
    store: _SegmentedStore,
    chunks: Iterable[bytes],
    *,
    options: ArtifactWriteOptions,
    profile: SegmentedArtifactProfile,
    context: Mapping[str, str],
    segment_kind: str,
    index_kind: str,
    expected_content_sha256: str | None = None,
    resume_checkpoint: SegmentedArtifactCheckpoint | None = None,
    on_checkpoint: Callable[[SegmentedArtifactCheckpoint], None] | None = None,
) -> ArtifactRef:
    """Persist segments, verify the complete tree, then publish one root.

    The caller must hold its publication fence and prevent direct external
    delivery of the selected segment and index kinds. A failure can leave
    unreferenced CAS pieces; they must never be treated as a published root.
    Resume requires an independently established digest of the complete source.
    Checkpoints are consumer-asserted; the caller owns their durable history.

    Args:
        store: Authorized exact-profile CAS writer and bounded reader.
        chunks: Source bytes, split into bounded segments by this operation.
        options: Root manifest and lineage options selected by the owner.
        profile: Owner-selected byte, page, and depth limits.
        context: Compact owner binding to preserve in the root and checkpoint.
        segment_kind: Protected kind used for source-bearing pieces.
        index_kind: Protected kind used for index pages.
        expected_content_sha256: Independently established complete source hash.
        resume_checkpoint: Previous consumer-asserted durable frontier.
        on_checkpoint: Record an attempt and each completed frontier.

    Returns:
        The exact selected CAS reference of the verified segmented root.

    Raises:
        ArtifactIntegrityError: A bound, source, checkpoint, or verification fails.
    """
    profile = _validated_profile(profile)
    if type(options) is not ArtifactWriteOptions:
        raise TypeError("segmented_artifact_options_invalid")
    options = deepcopy(options)
    node_canon = _canon_info_for_spec(CanonSpec(), options.canon, violation_type=CanonViolation)
    if (
        type(segment_kind) is not str
        or type(index_kind) is not str
        or not segment_kind
        or not index_kind
        or len({segment_kind, index_kind, options.kind}) != 3
    ):
        raise ValueError("segmented_artifact_kinds_invalid")
    context_value = _bounded_context(context, profile.max_node_bytes)
    if expected_content_sha256 is not None and (
        type(expected_content_sha256) is not str
        or re.fullmatch(r"[0-9a-f]{64}", expected_content_sha256) is None
    ):
        raise ValueError("segmented_artifact_source_digest_invalid")
    if (resume_checkpoint is not None or on_checkpoint is not None) and (
        expected_content_sha256 is None
    ):
        raise ValueError("segmented_artifact_source_digest_required")
    options_sha = _options_binding(options, profile.max_node_bytes)
    checkpoint = None
    if resume_checkpoint is not None:
        if type(resume_checkpoint) is not SegmentedArtifactCheckpoint:
            raise TypeError("segmented_artifact_checkpoint_invalid")
        checkpoint = SegmentedArtifactCheckpoint.model_validate(resume_checkpoint.model_dump())
        if (
            checkpoint.context != context_value
            or checkpoint.options_sha256 != options_sha
            or checkpoint.expected_content_sha256 != expected_content_sha256
            or checkpoint.segment_kind != segment_kind
            or checkpoint.index_kind != index_kind
            or checkpoint.segment_bytes != profile.max_segment_bytes
            or checkpoint.fanout != profile.fanout
            or len(checkpoint.frontier) > profile.max_depth + 1
            or any(len(level) >= profile.fanout for level in checkpoint.frontier)
        ):
            raise ArtifactIntegrityError("segmented_artifact_checkpoint_binding_mismatch")
        frontier_nodes = [node for level in reversed(checkpoint.frontier) for node in level]
        if (
            (not frontier_nodes and checkpoint.segment_count != 0)
            or sum(node.byte_size for node in frontier_nodes) != checkpoint.logical_segment_bytes
            or sum(node.segment_count for node in frontier_nodes) != checkpoint.segment_count
            or any(
                node.height != level
                for level, entries in enumerate(checkpoint.frontier)
                for node in entries
            )
        ):
            raise ArtifactIntegrityError("segmented_artifact_checkpoint_frontier_invalid")
    segment_options = replace(
        options,
        kind=segment_kind,
        canon=None,
        media_type="application/octet-stream",
        schema=SchemaInfo(name=_CHUNK_SCHEMA, version="1"),
        inputs=None,
        same_input_closure=None,
        authority=None,
    )
    levels: list[list[_SegmentNode]] = (
        [list(level) for level in checkpoint.frontier] if checkpoint is not None else []
    )
    index_bytes = 0
    attempted_segment_bytes = checkpoint.attempted_segment_bytes if checkpoint else 0
    attempted_index_bytes = checkpoint.attempted_index_bytes if checkpoint else 0
    attempted_root_bytes = checkpoint.attempted_root_bytes if checkpoint else 0
    durable_checkpoint = checkpoint

    def publish_checkpoint(current: SegmentedArtifactCheckpoint) -> None:
        if on_checkpoint is None:
            return
        if len(current.model_dump_json().encode("utf-8")) > profile.max_node_bytes * (
            profile.max_depth + 1
        ):
            raise ArtifactIntegrityError("segmented_artifact_checkpoint_limit_exceeded")
        try:
            on_checkpoint(current.model_copy(deep=True))
        except Exception as exc:
            raise ArtifactIntegrityError("segmented_artifact_checkpoint_consumer_failed") from exc

    def record_attempt(member: Literal["segment", "index", "root"], byte_count: int) -> None:
        nonlocal attempted_segment_bytes, attempted_index_bytes, attempted_root_bytes
        if member == "segment":
            attempted_segment_bytes += byte_count
        elif member == "index":
            attempted_index_bytes += byte_count
        else:
            attempted_root_bytes += byte_count
        if on_checkpoint is None:
            return
        if durable_checkpoint is None:
            raise ArtifactIntegrityError("segmented_artifact_checkpoint_frontier_invalid")
        publish_checkpoint(
            durable_checkpoint.model_copy(
                update={
                    "attempted_segment_bytes": attempted_segment_bytes,
                    "attempted_index_bytes": attempted_index_bytes,
                    "attempted_root_bytes": attempted_root_bytes,
                }
            )
        )

    def page_for(children: list[_SegmentNode]) -> _SegmentNode:
        nonlocal index_bytes
        if len(children) == 1:
            return children[0]
        height = 1 + max(child.height for child in children)
        if height > profile.max_depth:
            raise ArtifactIntegrityError("segmented_artifact_depth_exceeded")
        page = _SegmentPage(children=tuple(children))
        payload = _encoded_node(page, profile.max_node_bytes)
        record_attempt("index", len(payload))
        page_options = replace(
            options,
            kind=index_kind,
            canon=node_canon,
            media_type="application/json",
            schema=SchemaInfo(name=_PAGE_SCHEMA, version="1"),
            inputs=[
                input_ref_from_artifact_ref(child.ref, role=f"segment_child_{number}")
                for number, child in enumerate(children)
            ],
            same_input_closure=None,
            authority=None,
        )
        ref = store.put_bytes(payload, page_options, return_selected_profile=True)
        index_bytes += len(payload)
        return _SegmentNode(
            node_type="index",
            ref=ref,
            byte_size=sum(child.byte_size for child in children),
            segment_count=sum(child.segment_count for child in children),
            height=height,
        )

    def push(node: _SegmentNode) -> None:
        level = 0
        while True:
            if level == len(levels):
                levels.append([])
            levels[level].append(node)
            if len(levels[level]) < profile.fanout:
                return
            node = page_for(levels[level])
            levels[level] = []
            level += 1

    digest = hashlib.sha256()
    total = 0
    count = 0
    pending = bytearray()

    def source_views() -> Iterator[memoryview]:
        for piece in chunks:
            if type(piece) is not bytes:
                raise TypeError("segmented_artifact_chunk_invalid")
            if piece:
                yield memoryview(piece)

    source = iter(source_views())
    remaining_source = memoryview(b"")
    if checkpoint is not None:
        tally = [0]
        previous = chain.from_iterable(
            _walk_segments(
                store,
                node,
                profile=profile,
                segment_kind=segment_kind,
                index_kind=index_kind,
                index_tally=tally,
            )
            for node in frontier_nodes
        )
        prior = memoryview(b"")
        remaining = checkpoint.logical_segment_bytes
        while remaining:
            if not remaining_source:
                try:
                    remaining_source = next(source)
                except StopIteration as exc:
                    raise ArtifactIntegrityError(
                        "segmented_artifact_source_prefix_changed"
                    ) from exc
            if not prior:
                try:
                    prior = memoryview(next(previous))
                except StopIteration as exc:
                    raise ArtifactIntegrityError(
                        "segmented_artifact_checkpoint_frontier_invalid"
                    ) from exc
            amount = min(len(remaining_source), len(prior), remaining)
            if remaining_source[:amount] != prior[:amount]:
                raise ArtifactIntegrityError("segmented_artifact_source_prefix_changed")
            digest.update(remaining_source[:amount])
            remaining_source = remaining_source[amount:]
            prior = prior[amount:]
            remaining -= amount
        if (
            prior
            or next(previous, None) is not None
            or digest.hexdigest() != checkpoint.prefix_sha256
            or tally[0] != checkpoint.logical_index_bytes
        ):
            raise ArtifactIntegrityError("segmented_artifact_checkpoint_frontier_invalid")
        total = checkpoint.logical_segment_bytes
        count = checkpoint.segment_count
        index_bytes = tally[0]

    def record_checkpoint() -> None:
        nonlocal durable_checkpoint
        if on_checkpoint is not None:
            if expected_content_sha256 is None:
                raise ArtifactIntegrityError("segmented_artifact_source_digest_required")
            current = SegmentedArtifactCheckpoint(
                context=context_value,
                options_sha256=options_sha,
                expected_content_sha256=expected_content_sha256,
                prefix_sha256=digest.hexdigest(),
                segment_kind=segment_kind,
                index_kind=index_kind,
                segment_bytes=profile.max_segment_bytes,
                fanout=profile.fanout,
                segment_count=count,
                logical_segment_bytes=total,
                logical_index_bytes=index_bytes,
                attempted_segment_bytes=attempted_segment_bytes,
                attempted_index_bytes=attempted_index_bytes,
                attempted_root_bytes=attempted_root_bytes,
                frontier=tuple(tuple(level) for level in levels),
            )
            if len(current.model_dump_json().encode("utf-8")) > profile.max_node_bytes * (
                profile.max_depth + 1
            ):
                raise ArtifactIntegrityError("segmented_artifact_checkpoint_limit_exceeded")
            try:
                on_checkpoint(current.model_copy(deep=True))
            except Exception as exc:
                raise ArtifactIntegrityError(
                    "segmented_artifact_checkpoint_consumer_failed"
                ) from exc
            durable_checkpoint = current

    def flush() -> None:
        nonlocal count
        data = bytes(pending)
        pending.clear()
        record_attempt("segment", len(data))
        ref = store.put_bytes(data, segment_options, return_selected_profile=True)
        push(
            _SegmentNode(
                node_type="segment", ref=ref, byte_size=len(data), segment_count=1, height=0
            )
        )
        count += 1
        record_checkpoint()

    if checkpoint is None:
        record_checkpoint()

    for view in chain((remaining_source,), source):
        while view:
            amount = min(len(view), profile.max_segment_bytes - len(pending))
            fragment = view[:amount]
            pending.extend(fragment)
            digest.update(fragment)
            total += amount
            view = view[amount:]
            if len(pending) == profile.max_segment_bytes:
                flush()
    if expected_content_sha256 is not None and digest.hexdigest() != expected_content_sha256:
        raise ArtifactIntegrityError("segmented_artifact_source_digest_mismatch")
    if pending or count == 0:
        flush()
    roots = [node for level in reversed(levels) for node in level]
    while len(roots) > 1:
        roots = [
            page_for(roots[i : i + profile.fanout]) for i in range(0, len(roots), profile.fanout)
        ]
    root = roots[0]
    expected = (total, digest.hexdigest())
    if (
        root.segment_count != count
        or _measure_segments(
            store, root, profile=profile, segment_kind=segment_kind, index_kind=index_kind
        )
        != expected
    ):
        raise ArtifactIntegrityError("segmented_artifact_content_mismatch")
    metadata = SegmentedArtifactMetadata(
        context=context_value,
        content_sha256=expected[1],
        byte_size=total,
        segment_count=count,
        root=root,
    )
    payload = _encoded_node(metadata, profile.max_node_bytes)
    root_options = replace(
        options,
        media_type="application/json",
        schema=SchemaInfo(name=_ROOT_SCHEMA, version="1"),
        canon=node_canon,
        inputs=[
            *(options.inputs or []),
            input_ref_from_artifact_ref(root.ref, role="segment_root"),
        ],
    )
    record_attempt("root", len(payload))
    ref = store.put_bytes(payload, root_options, return_selected_profile=True)
    if _read_node_bytes(store, ref, profile=profile, schema=_ROOT_SCHEMA) != payload:
        raise ArtifactIntegrityError("segmented_artifact_root_readback_mismatch")
    return ref


def read_segmented_artifact_metadata(
    store: _SegmentedStore, ref: ArtifactRef, *, profile: SegmentedArtifactProfile
) -> SegmentedArtifactMetadata:
    """Read one bounded root without authorizing or traversing its segments.

    Args:
        store: Authorized bounded CAS reader.
        ref: Exact selected root reference.
        profile: Owner-selected byte and tree limits.

    Returns:
        Root metadata whose context remains a producer assertion.
    """
    profile = _validated_profile(profile)
    return SegmentedArtifactMetadata.model_validate_json(
        _read_node_bytes(store, ref, profile=profile, schema=_ROOT_SCHEMA)
    )


def iter_segmented_artifact(
    store: _SegmentedStore,
    ref: ArtifactRef,
    *,
    profile: SegmentedArtifactProfile,
    expected_context: Mapping[str, str],
    segment_kind: str,
    index_kind: str,
) -> Iterator[bytes]:
    """Verify a complete owner-bound tree, then stream and recheck its bytes.

    ``expected_context`` must come from the independently authorized owner, not
    the root itself. A caller must exhaust this iterator before asserting a
    complete result; direct out-of-protocol filesystem mutation is not excluded.

    Args:
        store: Authorized bounded CAS reader.
        ref: Exact selected root reference.
        profile: Owner-selected byte and tree limits.
        expected_context: Binding independently resolved by the owner.
        segment_kind: Expected protected kind of source-bearing pieces.
        index_kind: Expected protected kind of index pages.

    Yields:
        Ordered source bytes after an independent complete-tree verification.

    Raises:
        ArtifactIntegrityError: The root, context, tree, or content is invalid.
    """
    profile = _validated_profile(profile)
    if (
        type(segment_kind) is not str
        or type(index_kind) is not str
        or not segment_kind
        or not index_kind
        or len({segment_kind, index_kind, ref.kind}) != 3
    ):
        raise ValueError("segmented_artifact_kinds_invalid")
    metadata = read_segmented_artifact_metadata(store, ref, profile=profile)
    if metadata.context != _bounded_context(expected_context, profile.max_node_bytes):
        raise ArtifactIntegrityError("segmented_artifact_context_mismatch")
    expected = (metadata.byte_size, metadata.content_sha256)
    if (
        _measure_segments(
            store, metadata.root, profile=profile, segment_kind=segment_kind, index_kind=index_kind
        )
        != expected
    ):
        raise ArtifactIntegrityError("segmented_artifact_content_mismatch")
    digest = hashlib.sha256()
    size = 0
    for chunk in _walk_segments(
        store, metadata.root, profile=profile, segment_kind=segment_kind, index_kind=index_kind
    ):
        digest.update(chunk)
        size += len(chunk)
        yield chunk
    if (size, digest.hexdigest()) != expected:
        raise ArtifactIntegrityError("segmented_artifact_content_changed")


__all__ = [
    "SegmentedArtifactCheckpoint",
    "SegmentedArtifactMetadata",
    "SegmentedArtifactProfile",
    "iter_segmented_artifact",
    "read_segmented_artifact_metadata",
    "write_segmented_artifact",
]
