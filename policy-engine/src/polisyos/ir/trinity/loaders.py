"""Public trinity loaders module API."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from polisyos.ir.analytics._owner_admission import (
    OwnedJSONRepresentation,
    declare_model_owner,
    owner_profile_for_spec,
)
from polisyos.ir.artifacts import (
    ArtifactStore,
    StorePutOptions,
    normalize_input_sequence,
)
from polisyos.ir.artifacts import (
    CanonInfo as ArtifactCanonInfo,
)
from polisyos.ir.artifacts import (
    SchemaInfo as ArtifactSchemaInfo,
)
from polisyos.ir.artifacts.io import (
    _get_owned_json_artifact,
    _put_owned_json_artifact,
    _put_owned_json_artifact_with_selected_view,
)
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    ProblemFrameManifest,
    ProblemFramePart,
    _check_frame_capacity_scope,
    _problem_frame_capacity_scope,
    _problem_frame_capacity_scope_is_live,
)
from polisyos.ir.migrations.base import CompatibilityMode
from polisyos.ir.model_layer.canon import CanonSpec, CanonViolation
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.registry.refs import ArtifactRefModel
from polisyos.ir.trinity import TRINITY_BUNDLE_SCHEMA_VERSION, TrinityBundle

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from pydantic import BaseModel

    from polisyos.ir.artifacts._lineage import InputRefLike
    from polisyos.ir.artifacts.contracts import ArtifactSelector
    from polisyos.ir.artifacts.io import _ProfiledJSONReader


class TrinityLoadError(ValueError):
    """Trinity load error exception."""

    pass


class FramePartStream(Protocol):
    """Read bytes from one caller-authorized part stream."""

    def read(self, size: int = -1) -> bytes:
        """Read no more than the requested number of bytes."""
        ...


def load_problem_frame_parts(
    manifest_bytes: bytes,
    *,
    manifest_ref: str,
    open_part: Callable[[str], AbstractContextManager[FramePartStream]],
    capacity: ProblemFrameCapacity,
    max_manifest_bytes: int,
    max_part_bytes: int,
    max_total_bytes: int,
    max_parts: int,
) -> ProblemFrame:
    """Read a bounded, content-bound manifest and assemble its frame.

    The trusted caller selects capacity and I/O limits and supplies an
    authorized binary reader. The result checks every declared part and its
    declared counts. The manifest remains a candidate declaration and cannot
    prove completeness against an external problem statement by itself.

    Args:
        manifest_bytes: Exact bytes of the selected manifest.
        manifest_ref: Expected content address of those bytes.
        open_part: Open an authorized binary stream for one content address.
        capacity: Caller-selected collection limits.
        max_manifest_bytes: Maximum bytes of the manifest.
        max_part_bytes: Maximum bytes read from any one part.
        max_total_bytes: Maximum sum of declared part bytes.
        max_parts: Maximum number of part references.

    Returns:
        The validated frame with its candidate manifest reference.

    Raises:
        TrinityLoadError: If limits, bindings, content, or coverage disagree.
    """
    limits = (max_manifest_bytes, max_part_bytes, max_total_bytes, max_parts)
    if any(type(value) is not int or value < 0 for value in limits):
        raise TrinityLoadError("problem frame part limits must be nonnegative integers")
    _check_frame_capacity_scope(capacity)
    if len(manifest_bytes) > max_manifest_bytes:
        raise TrinityLoadError("problem frame manifest exceeds selected byte limit")
    actual_manifest_ref = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"
    if manifest_ref != actual_manifest_ref:
        raise TrinityLoadError("problem frame manifest content mismatch")
    context = {"problem_frame_capacity": capacity}
    manifest = ProblemFrameManifest.model_validate_json(manifest_bytes, context=context)
    if manifest.capacity_profile != capacity:
        raise TrinityLoadError("problem frame manifest capacity mismatch")
    if len(manifest.parts) > max_parts:
        raise TrinityLoadError("problem frame manifest exceeds selected part count")
    if sum(ref.bytes for ref in manifest.parts) > max_total_bytes:
        raise TrinityLoadError("problem frame parts exceed selected total bytes")

    collections: dict[str, list[Any]] = {
        name: []
        for name in ProblemFramePart.model_fields
        if name not in {"schema_version", "problem_id", "part_id"}
    }
    expected = manifest.expected_counts.model_dump()
    for name, count in expected.items():
        if count > getattr(capacity, f"max_{name}"):
            raise TrinityLoadError(f"problem frame declared count exceeds capacity for {name}")
    for ref in manifest.parts:
        if ref.bytes > max_part_bytes:
            raise TrinityLoadError("problem frame part exceeds selected byte limit")
        try:
            with open_part(ref.content_ref) as stream:
                buf = bytearray()
                while len(buf) <= ref.bytes:
                    piece = stream.read(min(65536, ref.bytes + 1 - len(buf)))
                    if not isinstance(piece, bytes):
                        raise TrinityLoadError("problem frame part reader must return bytes")
                    if not piece:
                        break
                    buf.extend(piece)
                    if len(buf) > ref.bytes:
                        raise TrinityLoadError("problem frame part byte count mismatch")
        except (KeyError, OSError) as exc:
            raise TrinityLoadError("problem frame part could not be read") from exc
        raw = bytes(buf)
        if len(raw) != ref.bytes or f"sha256:{hashlib.sha256(raw).hexdigest()}" != ref.content_ref:
            raise TrinityLoadError("problem frame part content mismatch")
        part = ProblemFramePart.model_validate_json(raw)
        if part.problem_id != manifest.problem_id or part.part_id != ref.part_id:
            raise TrinityLoadError("problem frame part identity mismatch")
        for name, items in collections.items():
            values = getattr(part, name)
            if len(items) + len(values) > expected[name]:
                raise TrinityLoadError(f"problem frame part count exceeded for {name}")
            items.extend(values)
    if any(len(items) != expected[name] for name, items in collections.items()):
        raise TrinityLoadError("problem frame part count incomplete")
    return ProblemFrame.model_validate(
        {
            "schema_version": "1.1",
            "problem_id": manifest.problem_id,
            "domain": manifest.domain,
            "domain_identity": manifest.domain_identity,
            "capacity_profile": capacity,
            "assembly_manifest_ref": manifest_ref,
            "assembly_coverage": "manifest_declared",
            "normative_frame": manifest.normative_frame,
            "narrative": manifest.narrative,
            "labels": manifest.labels,
            "notes": manifest.notes,
            **collections,
        },
        context=context,
    )


_TRINITY_BUNDLE_POLICY = ("ir.trinity.trinity_bundle.wire-law", "1")
_TRINITY_BUNDLE_OWNER = declare_model_owner(
    TrinityBundle,
    contract_id="ir.trinity.trinity_bundle.owner.v1",
    dto_fqn="polisyos.ir.trinity.TrinityBundle",
    abi_key="ir.trinity.trinity_bundle.owner.v1.dto-abi.v1",
    registry_key="ir.trinity_bundle",
    kind=TrinityBundle.ARTIFACT_KIND,
    media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
    purpose="trinity_bundle",
    policy_revision="ir.trinity.trinity_bundle.owner.v1.admission.v1",
    accepted_wire_policies=(_TRINITY_BUNDLE_POLICY,),
    payload_version_field="schema_version",
    validate_profile=owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=(
        OwnedJSONRepresentation(
            schema_name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
            schema_version=TRINITY_BUNDLE_SCHEMA_VERSION,
            payload_version=TRINITY_BUNDLE_SCHEMA_VERSION,
            wire_policy_ref=_TRINITY_BUNDLE_POLICY[0],
            wire_policy_revision=_TRINITY_BUNDLE_POLICY[1],
            profile_ref=None,
            compatibility=CompatibilityMode.NONE,
            notes=(
                (
                    "Exact owner-bound TrinityBundle JSON representation;"
                    " unknown history remains opaque."
                ),
            ),
            readable=True,
            writable=True,
            current=True,
            default_write=True,
            readable_from=(),
        ),
    ),
)


def _parse_str_payload(payload: str, *, fmt: str) -> object:
    text = payload.strip()
    if fmt == "json":
        return json.loads(text)
    if fmt == "yaml":
        import yaml

        return yaml.safe_load(text)
    # auto
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        import yaml

        return yaml.safe_load(text)


def _parse_bytes_payload(payload: bytes, *, fmt: str) -> object:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TrinityLoadError("Payload bytes must be UTF-8 decodable") from exc
    return _parse_str_payload(text, fmt=fmt)


def _normalize_payload(payload: object, *, fmt: str) -> object:
    if isinstance(payload, (str, bytes)):
        return (
            _parse_str_payload(payload, fmt=fmt)
            if isinstance(payload, str)
            else _parse_bytes_payload(payload, fmt=fmt)
        )
    return payload


def _ensure_mapping(payload: object, *, label: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise TrinityLoadError(f"{label} payload must be a mapping")
    return payload


def _ensure_schema_version(payload: Mapping[str, Any], *, target: str) -> None:
    version = payload.get("schema_version")
    if version is None:
        raise TrinityLoadError("schema_version is required")
    if str(version) != target:
        raise TrinityLoadError(f"Unsupported schema_version '{version}'; expected '{target}'")


def load_problem_frame(
    payload: bytes | str | Mapping[str, Any] | ProblemFrame,
    *,
    fmt: str = "auto",
    target_schema_version: str = "1.0",
    validation_context: dict[str, Any] | None = None,
) -> ProblemFrame:
    """Load a problem frame using the caller's selected capacity, if any."""
    if isinstance(payload, ProblemFrame):
        if payload.schema_version != target_schema_version:
            raise TrinityLoadError(
                "Unsupported schema_version '"
                f"{payload.schema_version}"
                "'; expected '"
                f"{target_schema_version}"
                "'"
            )
        if (
            payload.capacity_profile is None
            and validation_context is None
            and not _problem_frame_capacity_scope_is_live()
        ):
            # Pydantic's model_copy(update=...) can create an invalid instance.
            # Preserve legacy object identity only after a real read validation.
            ProblemFrame.model_validate(payload.model_dump(mode="python"))
            return payload
        return ProblemFrame.model_validate(
            payload.model_dump(mode="python"), context=validation_context
        )
    parsed = _normalize_payload(payload, fmt=fmt)
    mapping = _ensure_mapping(parsed, label="ProblemFrame")
    _ensure_schema_version(mapping, target=target_schema_version)
    return ProblemFrame.model_validate(mapping, context=validation_context)


def load_policy_spec(
    payload: bytes | str | Mapping[str, Any] | PolicySpec,
    *,
    fmt: str = "auto",
    target_schema_version: str = "1.0",
) -> PolicySpec:
    """Load policy spec."""
    if isinstance(payload, PolicySpec):
        if payload.schema_version != target_schema_version:
            raise TrinityLoadError(
                "Unsupported schema_version '"
                f"{payload.schema_version}"
                "'; expected '"
                f"{target_schema_version}"
                "'"
            )
        return payload
    parsed = _normalize_payload(payload, fmt=fmt)
    mapping = _ensure_mapping(parsed, label="PolicySpec")
    _ensure_schema_version(mapping, target=target_schema_version)
    return PolicySpec.model_validate(mapping)


def load_model_spec(
    payload: bytes | str | Mapping[str, Any] | ModelSpec,
    *,
    fmt: str = "auto",
    target_schema_version: str = "1.0",
) -> ModelSpec:
    """Load model spec."""
    if isinstance(payload, ModelSpec):
        if payload.schema_version != target_schema_version:
            raise TrinityLoadError(
                "Unsupported schema_version '"
                f"{payload.schema_version}"
                "'; expected '"
                f"{target_schema_version}"
                "'"
            )
        return payload
    parsed = _normalize_payload(payload, fmt=fmt)
    mapping = _ensure_mapping(parsed, label="ModelSpec")
    _ensure_schema_version(mapping, target=target_schema_version)
    return ModelSpec.model_validate(mapping)


def load_trinity_bundle(
    payload: bytes | str | Mapping[str, Any] | TrinityBundle,
    *,
    fmt: str = "auto",
    target_schema_version: str = TRINITY_BUNDLE_SCHEMA_VERSION,
    validation_context: dict[str, Any] | None = None,
) -> TrinityBundle:
    """Load trinity bundle."""
    if isinstance(payload, TrinityBundle):
        if payload.schema_version != target_schema_version:
            raise TrinityLoadError(
                "Unsupported schema_version '"
                f"{payload.schema_version}"
                "'; expected '"
                f"{target_schema_version}"
                "'"
            )
        if (
            payload.problem_frame.capacity_profile is None
            and validation_context is None
            and not _problem_frame_capacity_scope_is_live()
        ):
            TrinityBundle.model_validate(payload.model_dump(mode="python"))
            return payload
        return TrinityBundle.model_validate(
            payload.model_dump(mode="python"), context=validation_context
        )
    parsed = _normalize_payload(payload, fmt=fmt)
    mapping = _ensure_mapping(parsed, label="TrinityBundle")
    _ensure_schema_version(mapping, target=target_schema_version)
    return TrinityBundle.model_validate(mapping, context=validation_context)


def _trinity_owner_error(exc: CanonViolation) -> TrinityLoadError:
    """Preserve the public Trinity refusal boundary for shared owner failures."""
    code = getattr(exc, "code", str(exc))
    if code in {
        "ir_owned_artifact_manifest_identity_invalid",
        "ir_owned_artifact_manifest_identity_mismatch",
        "ir_owned_artifact_owner_contract_mismatch",
        "ir_owned_artifact_representation_unregistered",
    }:
        return TrinityLoadError("TrinityBundle artifact manifest does not match its IR owner")
    if code == "ir_owned_artifact_profile_refused":
        return TrinityLoadError("TrinityBundle artifact profile does not match its IR owner")
    if code in {
        "ir_owned_artifact_payload_version_invalid",
        "ir_owned_artifact_representation_unreadable",
    }:
        return TrinityLoadError(
            "Unsupported schema_version; TrinityBundle payload is"
            " not an admitted owner representation"
        )
    return TrinityLoadError("TrinityBundle artifact failed IR owner admission")


def persist_trinity_bundle_artifact(
    store: ArtifactStore,
    bundle: TrinityBundle,
    *,
    inputs: Sequence[InputRefLike] | None = None,
    tenant_context: BaseModel | Mapping[str, Any] | None = None,
    problem_frame_capacity: ProblemFrameCapacity | None = None,
) -> ArtifactRefModel:
    """Persist a Trinity bundle under its exact owner-declared JSON representation.

    A supplied context is frozen into selected owner-write options before emission.
    Non-null values must match the store's typed tenant-context contract.
    None remains intentionally unscoped and is never inferred from ambient scope.
    An expanded frame requires the exact caller-selected capacity profile.
    """
    with _problem_frame_capacity_scope(problem_frame_capacity):
        return _persist_trinity_bundle_artifact(
            store, bundle, inputs=inputs, tenant_context=tenant_context
        )


def _persist_trinity_bundle_artifact(
    store: ArtifactStore,
    bundle: TrinityBundle,
    *,
    inputs: Sequence[InputRefLike] | None,
    tenant_context: BaseModel | Mapping[str, Any] | None,
) -> ArtifactRefModel:
    canon_spec = CanonSpec(forbid_floats=False)
    payload = bundle.model_dump(mode="json")
    if tenant_context is None:
        selected_ref = _put_owned_json_artifact(
            store,
            payload,
            owner=_TRINITY_BUNDLE_OWNER,
            schema_name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
            schema_version=TRINITY_BUNDLE_SCHEMA_VERSION,
            inputs=inputs,
            canon_spec=canon_spec,
        )
    else:
        write_options = StorePutOptions(
            kind=_TRINITY_BUNDLE_OWNER.kind,
            media_type=_TRINITY_BUNDLE_OWNER.media_type,
            schema=ArtifactSchemaInfo(
                name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
                version=TRINITY_BUNDLE_SCHEMA_VERSION,
            ),
            inputs=normalize_input_sequence(inputs),
            canon=ArtifactCanonInfo.from_spec(canon_spec),
            tenant_context=tenant_context,
        )
        selected_ref = _put_owned_json_artifact_with_selected_view(
            store,
            payload,
            owner=_TRINITY_BUNDLE_OWNER,
            write_options=write_options,
            canon_spec=canon_spec,
        )
    return ArtifactRefModel.from_selected_write(selected_ref)


def load_trinity_bundle_artifact(
    store: _ProfiledJSONReader,
    selector: ArtifactSelector,
    *,
    problem_frame_capacity: ProblemFrameCapacity | None = None,
) -> TrinityBundle:
    """Load a persisted Trinity bundle through exact owner and profile admission."""
    with _problem_frame_capacity_scope(problem_frame_capacity):
        try:
            return _get_owned_json_artifact(store, selector, owner=_TRINITY_BUNDLE_OWNER)
        except CanonViolation as exc:
            raise _trinity_owner_error(exc) from exc


__all__ = [
    "TrinityLoadError",
    "load_model_spec",
    "load_policy_spec",
    "load_problem_frame",
    "load_problem_frame_parts",
    "load_trinity_bundle",
    "load_trinity_bundle_artifact",
    "persist_trinity_bundle_artifact",
]
