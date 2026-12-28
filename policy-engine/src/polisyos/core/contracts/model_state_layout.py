"""Selected layout identity for model-owned scalar GLOBAL state slots."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
from polisyos.ir.kernel import SlotSpec

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_SLOT_ID = re.compile(r"^[a-z][a-z0-9_.]{0,199}$")


def model_scalar_state_slot_spec_digest(slot_spec: SlotSpec) -> str:
    """Hash the complete registered slot descriptor using the layout's wire rule."""

    if type(slot_spec) is not SlotSpec:
        raise TypeError("model_scalar_state_slot_spec_required")
    payload = json.dumps(
        slot_spec.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


class ModelScalarStateLayoutRef(ArtifactRef):
    """Require the exact CAS view of one selected scalar-state layout."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["foundry.model_scalar_state_layout"] = "foundry.model_scalar_state_layout"
    media_type: Literal["application/json"] = "application/json"
    manifest_profile_sha256: str = Field(pattern=_SHA256.pattern, strict=True)


class ModelScalarStateSlot(BaseModel):
    """One scalar GLOBAL stock's identity and physical position in a selected layout."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    slot_id: str = Field(min_length=1, max_length=200, strict=True)
    index: int = Field(ge=0, strict=True)
    slot_spec_sha256: str = Field(pattern=_SHA256.pattern, strict=True)
    scope: Literal["global"] = "global"
    kind: Literal["stock"] = "stock"
    value_type: Literal["decimal"] = "decimal"
    dtype: Literal["float32"] = "float32"
    shape: tuple[int, ...] = ()

    @model_validator(mode="after")
    def validate_slot_descriptor(self) -> ModelScalarStateSlot:
        """Keep the first carrier limited to named scalar GLOBAL stocks."""

        if _SLOT_ID.fullmatch(self.slot_id) is None:
            raise ValueError("model_scalar_state_slot_id_invalid")
        if self.shape != ():
            raise ValueError("model_scalar_state_slot_must_be_scalar")
        return self


class ModelScalarStateLayout(BaseModel):
    """Exact selected registry and slot-index mapping for a model scalar state vector.

    The array index is only a physical address. The registry bundle reference,
    slot ID, slot-spec digest, and this complete layout digest bind its meaning.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0", "2.0"] = "1.0"
    registry_bundle_ref: ArtifactRef
    slots: tuple[ModelScalarStateSlot, ...] = Field(min_length=1)
    layout_sha256: str = Field(pattern=_SHA256.pattern, strict=True)

    @model_validator(mode="after")
    def validate_selected_layout(self) -> ModelScalarStateLayout:
        """Require exact selected identity, canonical ordering, and a complete digest."""

        if self.schema_version == "1.0" and len(self.slots) > 256:
            raise ValueError("model_scalar_state_layout_v1_slot_limit_exceeded")
        if self.registry_bundle_ref.manifest_profile_sha256 is None:
            raise ValueError("model_scalar_state_registry_bundle_profile_required")
        if (
            self.registry_bundle_ref.kind != "core.registry_bundle"
            or self.registry_bundle_ref.media_type != "application/json"
        ):
            raise ValueError("model_scalar_state_registry_bundle_ref_invalid")
        slot_ids = tuple(slot.slot_id for slot in self.slots)
        indices = tuple(slot.index for slot in self.slots)
        if len(set(slot_ids)) != len(slot_ids):
            raise ValueError("model_scalar_state_slot_ids_must_be_unique")
        if indices != tuple(range(len(self.slots))):
            raise ValueError("model_scalar_state_indices_must_be_contiguous_and_ordered")
        if slot_ids != tuple(sorted(slot_ids)):
            raise ValueError("model_scalar_state_slots_must_be_canonically_ordered")
        expected = model_scalar_state_layout_digest(
            registry_bundle_ref=self.registry_bundle_ref,
            slots=self.slots,
            schema_version=self.schema_version,
        )
        if self.layout_sha256 != expected:
            raise ValueError("model_scalar_state_layout_digest_mismatch")
        return self

    def slot(self, slot_id: str) -> ModelScalarStateSlot:
        """Resolve one semantic slot ID without treating its index as identity."""

        for descriptor in self.slots:
            if descriptor.slot_id == slot_id:
                return descriptor
        raise KeyError("model_scalar_state_slot_not_in_selected_layout")


def model_scalar_state_layout_digest(
    *,
    registry_bundle_ref: ArtifactRef,
    slots: tuple[ModelScalarStateSlot, ...],
    schema_version: Literal["1.0", "2.0"] = "1.0",
) -> str:
    """Hash the complete selected registry reference and slot-to-index mapping."""

    payload = {
        "schema_version": schema_version,
        "registry_bundle_ref": {
            "artifact_id": str(registry_bundle_ref.artifact_id),
            "kind": registry_bundle_ref.kind,
            "media_type": registry_bundle_ref.media_type,
            "manifest_profile_sha256": registry_bundle_ref.manifest_profile_sha256,
        },
        "registry_bundle_identity": list(artifact_ref_identity_key(registry_bundle_ref)),
        "slots": [slot.model_dump(mode="json") for slot in slots],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


class ModelAgentBooleanStateLayoutRef(ArtifactRef):
    """Require the exact CAS view of one selected per-agent Boolean layout."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["foundry.model_agent_boolean_state_layout"] = (
        "foundry.model_agent_boolean_state_layout"
    )
    media_type: Literal["application/json"] = "application/json"
    manifest_profile_sha256: str = Field(pattern=_SHA256.pattern, strict=True)


class ModelAgentBooleanStateSeedRef(ArtifactRef):
    """Require the exact CAS view of one candidate per-agent Boolean seed."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["foundry.model_agent_boolean_state_seed"] = (
        "foundry.model_agent_boolean_state_seed"
    )
    media_type: Literal["application/json"] = "application/json"
    manifest_profile_sha256: str = Field(pattern=_SHA256.pattern, strict=True)


class ModelAgentBooleanStateSlot(BaseModel):
    """One registered per-agent Boolean stock's identity and layout position."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    slot_id: str = Field(min_length=1, max_length=200, strict=True)
    index: int = Field(ge=0, strict=True)
    slot_spec_sha256: str = Field(pattern=_SHA256.pattern, strict=True)
    scope: Literal["per_agent"] = "per_agent"
    kind: Literal["stock"] = "stock"
    value_type: Literal["bool"] = "bool"
    dtype: Literal["bool"] = "bool"
    shape: tuple[int, ...] = ()

    @model_validator(mode="after")
    def validate_slot_descriptor(self) -> ModelAgentBooleanStateSlot:
        """Keep this carrier limited to explicitly registered row-wise bits."""

        if _SLOT_ID.fullmatch(self.slot_id) is None:
            raise ValueError("model_agent_boolean_state_slot_id_invalid")
        if self.shape != ():
            raise ValueError("model_agent_boolean_state_slot_must_be_one_bit_per_agent")
        return self


class ModelAgentBooleanStateLayout(BaseModel):
    """Exact selected registry and slot-index mapping for per-agent Boolean state.

    The row index is a position within the exact opening Foundry snapshot. It
    is not an external or durable entity identifier. The registry bundle,
    registered slot descriptor digests, and complete layout digest bind the
    meaning of each carrier column.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0", "2.0"] = "1.0"
    registry_bundle_ref: ArtifactRef
    slots: tuple[ModelAgentBooleanStateSlot, ...] = Field(min_length=1)
    layout_sha256: str = Field(pattern=_SHA256.pattern, strict=True)

    @model_validator(mode="after")
    def validate_selected_layout(self) -> ModelAgentBooleanStateLayout:
        """Require exact selected identity, canonical order, and complete digest."""

        if self.schema_version == "1.0" and len(self.slots) > 256:
            raise ValueError("model_agent_boolean_state_layout_v1_slot_limit_exceeded")
        if self.registry_bundle_ref.manifest_profile_sha256 is None:
            raise ValueError("model_agent_boolean_state_registry_bundle_profile_required")
        if (
            self.registry_bundle_ref.kind != "core.registry_bundle"
            or self.registry_bundle_ref.media_type != "application/json"
        ):
            raise ValueError("model_agent_boolean_state_registry_bundle_ref_invalid")
        slot_ids = tuple(slot.slot_id for slot in self.slots)
        indices = tuple(slot.index for slot in self.slots)
        if len(set(slot_ids)) != len(slot_ids):
            raise ValueError("model_agent_boolean_state_slot_ids_must_be_unique")
        if indices != tuple(range(len(self.slots))):
            raise ValueError("model_agent_boolean_state_indices_must_be_contiguous_and_ordered")
        if slot_ids != tuple(sorted(slot_ids)):
            raise ValueError("model_agent_boolean_state_slots_must_be_canonically_ordered")
        expected = model_agent_boolean_state_layout_digest(
            registry_bundle_ref=self.registry_bundle_ref,
            slots=self.slots,
            schema_version=self.schema_version,
        )
        if self.layout_sha256 != expected:
            raise ValueError("model_agent_boolean_state_layout_digest_mismatch")
        return self

    def slot(self, slot_id: str) -> ModelAgentBooleanStateSlot:
        """Resolve one semantic ID without treating its index as identity."""

        for descriptor in self.slots:
            if descriptor.slot_id == slot_id:
                return descriptor
        raise KeyError("model_agent_boolean_state_slot_not_in_selected_layout")


def model_agent_boolean_state_layout_digest(
    *,
    registry_bundle_ref: ArtifactRef,
    slots: tuple[ModelAgentBooleanStateSlot, ...],
    schema_version: Literal["1.0", "2.0"] = "1.0",
) -> str:
    """Hash selected registry identity and slot-to-index mapping."""

    payload = {
        "schema_version": schema_version,
        "registry_bundle_ref": {
            "artifact_id": str(registry_bundle_ref.artifact_id),
            "kind": registry_bundle_ref.kind,
            "media_type": registry_bundle_ref.media_type,
            "manifest_profile_sha256": registry_bundle_ref.manifest_profile_sha256,
        },
        "registry_bundle_identity": list(artifact_ref_identity_key(registry_bundle_ref)),
        "slots": [slot.model_dump(mode="json") for slot in slots],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


class ModelAgentBooleanStateSeedSlot(BaseModel):
    """Known and true rows for one selected slot in a candidate seed."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    slot_id: str = Field(min_length=1, max_length=200, strict=True)
    present_rows: tuple[int, ...]
    true_rows: tuple[int, ...]

    @model_validator(mode="after")
    def validate_row_sets(self) -> ModelAgentBooleanStateSeedSlot:
        """Require canonical row sets and keep true rows inside known rows."""

        if _SLOT_ID.fullmatch(self.slot_id) is None:
            raise ValueError("model_agent_boolean_state_seed_slot_id_invalid")
        if tuple(sorted(set(self.present_rows))) != self.present_rows:
            raise ValueError("model_agent_boolean_state_seed_present_rows_not_canonical")
        if tuple(sorted(set(self.true_rows))) != self.true_rows:
            raise ValueError("model_agent_boolean_state_seed_true_rows_not_canonical")
        if not set(self.true_rows) <= set(self.present_rows):
            raise ValueError("model_agent_boolean_state_seed_true_rows_must_be_present")
        if any(type(row) is not int or row < 0 for row in (*self.present_rows, *self.true_rows)):
            raise ValueError("model_agent_boolean_state_seed_row_invalid")
        return self


class ModelAgentBooleanStateSeed(BaseModel):
    """Candidate-only, source-bound initial values for selected registered slots.

    ``row`` always means an array position in ``data_snapshot_ref``'s matching
    Foundry state, not a person, household, or other external identifier. This
    artifact can seed a simulation candidate and cannot establish an event or
    policy effect.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0", "2.0"] = "1.0"
    authority_status: Literal["candidate_unverified"] = "candidate_unverified"
    registry_bundle_ref: ArtifactRef
    data_snapshot_ref: ArtifactRef
    source_ref: ArtifactRef
    agent_count: int = Field(ge=1, strict=True)
    valid_time_scope: str = Field(min_length=1, strict=True)
    tx_time_scope: str = Field(min_length=1, strict=True)
    slots: tuple[ModelAgentBooleanStateSeedSlot, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_selected_seed(self) -> ModelAgentBooleanStateSeed:
        """Bind the synthetic seed to exact selected source views and row count."""

        if self.schema_version == "1.0" and len(self.slots) > 256:
            raise ValueError("model_agent_boolean_state_seed_v1_slot_limit_exceeded")
        refs = (self.registry_bundle_ref, self.data_snapshot_ref, self.source_ref)
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("model_agent_boolean_state_seed_selected_refs_required")
        if (
            self.registry_bundle_ref.kind != "core.registry_bundle"
            or self.registry_bundle_ref.media_type != "application/json"
        ):
            raise ValueError("model_agent_boolean_state_seed_registry_ref_invalid")
        slot_ids = tuple(slot.slot_id for slot in self.slots)
        if slot_ids != tuple(sorted(slot_ids)) or len(set(slot_ids)) != len(slot_ids):
            raise ValueError("model_agent_boolean_state_seed_slots_not_canonical")
        if any(row >= self.agent_count for slot in self.slots for row in slot.present_rows):
            raise ValueError("model_agent_boolean_state_seed_row_out_of_range")
        return self
