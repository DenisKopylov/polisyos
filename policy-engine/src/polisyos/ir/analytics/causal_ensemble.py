"""Represent structural-uncertainty ensembles over causal graph candidates."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.ir.analytics.uncertainty import (
    DistributionFamily,
    IntervalSemantics,
    PropagationMethod,
    UncertaintyEnvelope,
    UncertaintySource,
)
from polisyos.ir.artifacts import ArtifactStore  # noqa: TC001
from polisyos.ir.artifacts._lineage import InputRefLike  # noqa: TC001
from polisyos.ir.artifacts.contracts import ArtifactOwnerDeclaration, CanonInfo
from polisyos.ir.artifacts.io import _get_owned_json_artifact, _put_owned_json_artifact
from polisyos.ir.migrations.base import (
    CompatibilityMode,
    IRRepresentationRegistration,
    ResolvedSchemaAdmission,
    register_ir_representation,
    register_schema_version,
)
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import CausalModelEnsembleRef

_CAUSAL_MODEL_ENSEMBLE_SCHEMA_VERSION = "1.0"
_CAUSAL_MODEL_ENSEMBLE_SCALABLE_SCHEMA_VERSION = "2.0"
_CAUSAL_MODEL_ENSEMBLE_V1_MEMBER_LIMIT = 10
CausalModelEnsembleSchemaVersion = Literal["1.0", "2.0"]


def causal_model_ensemble_schema_version_for_member_count(
    member_count: int,
) -> CausalModelEnsembleSchemaVersion:
    """Select the smallest supported exact schema for an ensemble size.

    The original 1.0 representation remains canonical through ten members.
    Larger ensembles use 2.0, whose member count is not capped by the schema.

    Args:
        member_count: Exact positive native integer member count.

    Returns:
        The version that must be bound to the ensemble payload and artifact.

    Raises:
        ValueError: If ``member_count`` is not an exact positive integer.
    """
    if type(member_count) is not int or member_count < 1:
        raise ValueError("member_count must be an exact positive integer")
    if member_count <= _CAUSAL_MODEL_ENSEMBLE_V1_MEMBER_LIMIT:
        return _CAUSAL_MODEL_ENSEMBLE_SCHEMA_VERSION
    return _CAUSAL_MODEL_ENSEMBLE_SCALABLE_SCHEMA_VERSION


class EnsembleMember(BaseModel):
    """One graph candidate inside a structural-uncertainty ensemble."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    graph_ref: str = Field(min_length=1)
    discovery_method: str = Field(min_length=1)
    weight: float = Field(ge=0.0, le=1.0)
    bootstrap_stability: float = Field(ge=0.0, le=1.0)


class CausalModelEnsemble(BaseModel):
    """Ensemble of causal models capturing structural uncertainty."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    SCHEMA_VERSION: ClassVar[str] = _CAUSAL_MODEL_ENSEMBLE_SCHEMA_VERSION
    SCALABLE_SCHEMA_VERSION: ClassVar[str] = _CAUSAL_MODEL_ENSEMBLE_SCALABLE_SCHEMA_VERSION
    schema_version: CausalModelEnsembleSchemaVersion = _CAUSAL_MODEL_ENSEMBLE_SCHEMA_VERSION
    members: list[EnsembleMember]
    consensus_graph_ref: str | None = None
    edge_inclusion_frequency: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_members_and_frequency(self) -> CausalModelEnsemble:
        n_members = len(self.members)
        if n_members < 1:
            raise ValueError("CausalModelEnsemble must contain at least one member")
        expected_schema_version = causal_model_ensemble_schema_version_for_member_count(n_members)
        if self.schema_version != expected_schema_version:
            raise ValueError(
                "schema_version must match the canonical version for this member count "
                f"({expected_schema_version} for {n_members} members)"
            )

        total_weight = sum(float(member.weight) for member in self.members)
        if not math.isfinite(total_weight):
            raise ValueError("member weights must be finite")
        if total_weight <= 0.0:
            raise ValueError("sum of member weights must be > 0")

        for edge_key, freq in self.edge_inclusion_frequency.items():
            if not edge_key:
                raise ValueError("edge_inclusion_frequency keys must be non-empty")
            if not (0.0 <= float(freq) <= 1.0):
                raise ValueError("edge_inclusion_frequency values must be in [0,1]")
        return self

    def to_uncertainty_envelope(
        self,
        query_results: dict[str, list[float]],
    ) -> UncertaintyEnvelope:
        """Summarize member draws without inventing estimator confidence.

        Args:
            query_results: Finite fixed-model query draws grouped by caller key.

        Returns:
            The existing pooled-draw median and empirical percentile range,
            explicitly heuristic and non-gating. Model selection weights remain
            structural model weights, not independent-information weights.
        """
        metadata = {
            "member_count": len(self.members),
            "edge_frequency_count": len(self.edge_inclusion_frequency),
            "aggregation_profile": "fixed_model_pooled_draw_range_v1",
            "authority_limitation": (
                "Fixed-model member draws do not establish estimator sampling confidence, "
                "independent information units, or empirical causal validity"
            ),
            "member_weight_role": "structural_model_weights_not_pooled_draw_probabilities",
            "member_weights": [float(member.weight) for member in self.members],
        }
        all_estimates: list[float] = []
        for estimates in query_results.values():
            for raw in estimates:
                value = float(raw)
                if math.isfinite(value):
                    all_estimates.append(value)

        if not all_estimates:
            sentinel = 1.0e12
            return UncertaintyEnvelope(
                schema_version=UncertaintyEnvelope.SCHEMA_VERSION,
                point_estimate=0.0,
                confidence_interval=(-sentinel, sentinel),
                confidence_level=None,
                distribution_family=DistributionFamily.UNKNOWN,
                source=UncertaintySource.ENSEMBLE,
                propagation_method=PropagationMethod.NONE,
                interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
                is_heuristic_ci=True,
                gate_eligible=False,
                metadata={
                    **metadata,
                    "empty_estimates": True,
                },
            )

        arr = np.asarray(all_estimates, dtype=float)
        return UncertaintyEnvelope(
            schema_version=UncertaintyEnvelope.SCHEMA_VERSION,
            point_estimate=float(np.median(arr)),
            confidence_interval=(
                float(np.percentile(arr, 2.5)),
                float(np.percentile(arr, 97.5)),
            ),
            confidence_level=None,
            distribution_family=DistributionFamily.UNKNOWN,
            source=UncertaintySource.ENSEMBLE,
            propagation_method=PropagationMethod.MONTE_CARLO,
            interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
            sample_size=int(arr.size),
            is_heuristic_ci=True,
            gate_eligible=False,
            metadata={
                **metadata,
                "consensus_graph_ref": self.consensus_graph_ref,
                "draw_group_count": len(query_results),
                "range_quantiles": [0.025, 0.975],
            },
        )


def _family_payload_version(value: object) -> str | None:
    """Return a strict embedded version, distinguishing absence from malformed null."""
    if not isinstance(value, Mapping):
        raise ValueError("owned family payload must be an object")
    if "schema_version" not in value:
        return None
    version = value["schema_version"]
    if type(version) is not str or not version.strip():
        raise ValueError("owned family payload schema_version must be a nonempty string")
    return version


def _family_source_mapping(value: object, admission: ResolvedSchemaAdmission) -> dict[str, Any]:
    """Bind payload bytes to the exact tuple already selected from the owner snapshot."""
    if not isinstance(value, Mapping):
        raise ValueError("owned family payload must be an object")
    if _family_payload_version(value) != admission.source_registration.payload_version:
        raise ValueError("payload version differs from exact registered tuple")
    return dict(value)


def _family_profile(profile: CanonInfo, row: IRRepresentationRegistration) -> bool:
    """Require the producer's actual canonicalization profile and no profile alias."""
    return (
        profile == CanonInfo.from_spec(CanonSpec(forbid_floats=False)) and row.profile_ref is None
    )


_ENSEMBLE_OWNER_POLICY = ("causal-model-ensemble-json", "1")
_ENSEMBLE_OWNER = ArtifactOwnerDeclaration(
    contract_id="polisyos.ir.analytics.causal_ensemble.CausalModelEnsemble",
    dto_fqn="polisyos.ir.analytics.causal_ensemble.CausalModelEnsemble",
    abi_key="causal_model_ensemble",
    registry_key="causal_model_ensemble",
    kind="ir.causal_model_ensemble",
    media_type="application/json",
    purpose="causal_model_ensemble",
    policy_revision="1",
    accepted_wire_policies=(_ENSEMBLE_OWNER_POLICY,),
    payload_version_of=_family_payload_version,
    validate_source=_family_source_mapping,
    project_for_consumer=lambda value, _admission: CausalModelEnsemble.model_validate(value),
    validate_profile=_family_profile,
)


def _register_ensemble_owner() -> None:
    """Register exact v1 legacy and v2 scalable typed ensemble rows."""
    versions = (
        (CausalModelEnsemble.SCHEMA_VERSION, False, False),
        (CausalModelEnsemble.SCALABLE_SCHEMA_VERSION, True, True),
    )
    for version, current, default_write in versions:
        register_schema_version(
            "causal_model_ensemble",
            version,
            compatibility=CompatibilityMode.NONE,
            notes=("CausalModelEnsemble exact owner JSON representation.",),
        )
        register_ir_representation(
            registry_key="causal_model_ensemble",
            owner_ref=_ENSEMBLE_OWNER.contract_id,
            dto_abi=_ENSEMBLE_OWNER.dto_fqn,
            wire_policy_ref=_ENSEMBLE_OWNER_POLICY[0],
            wire_policy_revision=_ENSEMBLE_OWNER_POLICY[1],
            schema_name="ir.causal_model_ensemble",
            schema_version=version,
            payload_version=version,
            writable=True,
            current=current,
            default_write=default_write,
        )


_register_ensemble_owner()


def persist_causal_model_ensemble(
    store: ArtifactStore,
    ensemble: CausalModelEnsemble,
    *,
    inputs: Sequence[InputRefLike] | None = None,
    schema_name: str = "ir.causal_model_ensemble",
    schema_version: CausalModelEnsembleSchemaVersion | None = None,
) -> CausalModelEnsembleRef:
    """Persist through the ensemble's exact owner-registered schema tuple.

    Small version-1 payloads preserve their historic bytes and registration.
    Larger version-2 payloads are selected by the model's bound schema version.
    """
    selected_schema_version = ensemble.schema_version if schema_version is None else schema_version
    ref = _put_owned_json_artifact(
        store,
        ensemble.model_dump(mode="json"),
        owner=_ENSEMBLE_OWNER,
        schema_name=schema_name,
        schema_version=selected_schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return CausalModelEnsembleRef.from_selected_write(ref)


def load_causal_model_ensemble(
    store: ArtifactStore,
    ref: CausalModelEnsembleRef,
) -> CausalModelEnsemble:
    """Load through exact owner-bound artifact admission."""
    return _get_owned_json_artifact(store, ref, owner=_ENSEMBLE_OWNER)


__all__ = [
    "CausalModelEnsemble",
    "CausalModelEnsembleSchemaVersion",
    "EnsembleMember",
    "causal_model_ensemble_schema_version_for_member_count",
    "load_causal_model_ensemble",
    "persist_causal_model_ensemble",
]
