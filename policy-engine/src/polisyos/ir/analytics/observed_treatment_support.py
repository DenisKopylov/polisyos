"""Represent the observed arms at a specified treatment comparison resolution."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator


class ObservedTreatmentStratum(BaseModel):
    """Assignment counts for an observed level of a covariate partition."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    columns: tuple[StrictInt, ...] = Field(min_length=1)
    level: tuple[Annotated[float, Field(strict=True, allow_inf_nan=False)], ...] = Field(
        min_length=1
    )
    n_treated: int = Field(ge=0, strict=True)
    n_control: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def _check_stratum(self) -> ObservedTreatmentStratum:
        if len(self.columns) != len(self.level) or len(set(self.columns)) != len(self.columns):
            raise ValueError("treatment_support_stratum_columns_invalid")
        if any(column < 0 for column in self.columns) or not (self.n_treated + self.n_control):
            raise ValueError("treatment_support_stratum_empty_or_invalid")
        return self


class ObservedTreatmentSupport(BaseModel):
    """Sample comparison coverage at the reported resolution.

    Counts attest to an observed comparison only. A positive count cannot
    establish exchangeability, adequate precision, or population positivity.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    resolution: Literal["sample", "observed_binary_margins", "declared_joint"]
    n_treated: int = Field(ge=0, strict=True)
    n_control: int = Field(ge=0, strict=True)
    strata: tuple[ObservedTreatmentStratum, ...] = ()

    @model_validator(mode="after")
    def _check_partitions(self) -> ObservedTreatmentSupport:
        if not (self.n_treated + self.n_control):
            raise ValueError("treatment_support_sample_empty")
        if bool(self.strata) != (self.resolution != "sample"):
            raise ValueError("treatment_support_resolution_mismatch")
        partitions: dict[tuple[int, ...], dict[tuple[float, ...], tuple[int, int]]] = {}
        for stratum in self.strata:
            levels = partitions.setdefault(stratum.columns, {})
            if stratum.level in levels:
                raise ValueError("treatment_support_stratum_duplicate")
            levels[stratum.level] = (stratum.n_treated, stratum.n_control)
        if self.resolution == "declared_joint" and len(partitions) != 1:
            raise ValueError("treatment_support_requires_one_joint_partition")
        for columns, levels in partitions.items():
            if self.resolution == "observed_binary_margins" and (
                len(columns) != 1 or levels.keys() != {(0.0,), (1.0,)}
            ):
                raise ValueError("treatment_support_binary_partition_invalid")
            if (
                sum(treated for treated, _ in levels.values()) != self.n_treated
                or sum(control for _, control in levels.values()) != self.n_control
            ):
                raise ValueError("treatment_support_partition_does_not_cover_sample")
        return self

    @property
    def missing_contrast(self) -> bool:
        """Return whether a required observed comparison lacks an arm."""
        return not (self.n_treated and self.n_control) or any(
            not (stratum.n_treated and stratum.n_control) for stratum in self.strata
        )
