"""Current numerical replay of the retained N13b consumer cohort."""

from __future__ import annotations

import hashlib
import statistics
import sys
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from polisyos.core import artifacts
from polisyos.fabric.data_plane import canonical_json_bytes, content_sha256
from polisyos.foundry.methods.catalog.forecasting import univariate
from polisyos.runtime.quality.derived_observations import consume_certified_derivation

from .layer3_gy_n13b_acceptance import (
    AcceptanceCaseReceipt,
    AcceptanceSelectionError,
    ConsumerMethodExecution,
    _StrictModel,
    _verify_acceptance_artifacts,
)

DEFAULT_ACCEPTANCE_CONSUMER_REPLAY = Path(
    "architecture/policy_design_case/layer3_gy_n13b_acceptance_consumer_replay_v2.json"
)
_SHA256 = r"^sha256:[0-9a-f]{64}$"
_ETS_METHOD = "forecasting.univariate.exponential_smoothing@1.0.0"
_THETA_METHOD = "forecasting.univariate.theta@1.0.0"
_PREDECESSOR_COHORT = (_ETS_METHOD, _THETA_METHOD)
type _ReplayStore = artifacts.FileSystemCAS | artifacts.ReadOnlyFileSystemCAS


class ConsumerReplayEnvironment(_StrictModel):
    """Input and arithmetic guarantees material to the current replay."""

    python_implementation: Literal["cpython"]
    python_major_minor: tuple[Literal[3], Literal[14]]
    mantissa_bits: Literal[53]
    radix: Literal[2]
    float_rounds: Literal[1]
    numpy_version: str = Field(min_length=1)
    statistics_source_sha256: str = Field(pattern=_SHA256)


class AcceptanceConsumerReplayReceipt(_StrictModel):
    """Same certified cohort replayed under a separately named numerical rule."""

    schema_version: Literal["policyos.layer3.gy.n13b.acceptance_consumer_replay.v2"] = (
        "policyos.layer3.gy.n13b.acceptance_consumer_replay.v2"
    )
    predecessor_receipt_sha256: str = Field(pattern=_SHA256)
    predecessor_file_sha256: str = Field(pattern=_SHA256)
    source_epoch: Literal[0]
    theta_numerical_rule: Literal["cpython-statistics-centred-ols-binary64.v1"] = (
        "cpython-statistics-centred-ols-binary64.v1"
    )
    forecast_owner_sha256: str = Field(pattern=_SHA256)
    replay_owner_sha256: str = Field(pattern=_SHA256)
    environment: ConsumerReplayEnvironment
    consumers: tuple[ConsumerMethodExecution, ConsumerMethodExecution]
    receipt_sha256: str = Field(pattern=_SHA256)

    @model_validator(mode="after")
    def _rule_is_bound_to_one_cohort(self) -> Self:
        if tuple(item.consumer_method_id for item in self.consumers) != _PREDECESSOR_COHORT:
            raise ValueError("consumer replay must cover the exact predecessor method cohort")
        ets, theta = (item.consumption for item in self.consumers)
        if (
            ets.certificate_artifact_id != theta.certificate_artifact_id
            or ets.derived_artifact_id != theta.derived_artifact_id
            or ets.series != theta.series
        ):
            raise ValueError("consumer replay must consume one certified series")
        content = self.model_dump(mode="json", exclude={"receipt_sha256"})
        if self.receipt_sha256 != content_sha256(content):
            raise ValueError("consumer replay identity must be recomputed")
        return self


def _bytes_sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _current_environment() -> ConsumerReplayEnvironment:
    return ConsumerReplayEnvironment.model_validate(
        {
            "python_implementation": sys.implementation.name,
            "python_major_minor": sys.version_info[:2],
            "mantissa_bits": sys.float_info.mant_dig,
            "radix": sys.float_info.radix,
            "float_rounds": sys.float_info.rounds,
            "numpy_version": univariate.np.__version__,
            "statistics_source_sha256": _bytes_sha256(Path(statistics.__file__).read_bytes()),
        }
    )


def build_acceptance_consumer_replay(
    store: _ReplayStore, predecessor_bytes: bytes
) -> AcceptanceConsumerReplayReceipt:
    """Reopen the frozen input cohort and actually execute both current projections."""

    predecessor = AcceptanceCaseReceipt.model_validate_json(predecessor_bytes)
    if tuple(item.consumer_method_id for item in predecessor.consumers) != _PREDECESSOR_COHORT:
        raise AcceptanceSelectionError("acceptance_consumer_replay_cohort_drift")
    certificate_ref = _verify_acceptance_artifacts(store, predecessor)
    executions = []
    for historical in predecessor.consumers:
        method_id = historical.consumer_method_id
        consumption = consume_certified_derivation(
            store, certificate_ref=certificate_ref, consumer_method_id=method_id
        )
        if consumption != historical.consumption:
            raise AcceptanceSelectionError("acceptance_consumer_replay_cohort_drift", method_id)
        series = [float(value) for value in consumption.series]
        if method_id == _THETA_METHOD:
            result = univariate.theta_centered_point_result(series, horizon=1, alpha=0.2)
        else:
            result = univariate.ExponentialSmoothingEstimator.pure_step(
                {"series": series}, {"horizon": 1}
            )["result"]
        projection = {"result": result}
        executions.append(
            ConsumerMethodExecution(
                consumer_method_id=method_id,
                consumption=consumption,
                result_projection=projection,
                result_sha256=content_sha256(projection),
            )
        )
    values = {
        "schema_version": "policyos.layer3.gy.n13b.acceptance_consumer_replay.v2",
        "predecessor_receipt_sha256": predecessor.receipt_sha256,
        "predecessor_file_sha256": _bytes_sha256(predecessor_bytes),
        "source_epoch": predecessor.source_epoch,
        "theta_numerical_rule": "cpython-statistics-centred-ols-binary64.v1",
        "forecast_owner_sha256": _bytes_sha256(Path(univariate.__file__).read_bytes()),
        "replay_owner_sha256": _bytes_sha256(Path(__file__).read_bytes()),
        "environment": _current_environment().model_dump(mode="json"),
        "consumers": [item.model_dump(mode="json") for item in executions],
    }
    return AcceptanceConsumerReplayReceipt.model_validate(
        {**values, "receipt_sha256": content_sha256(values)}
    )


def verify_acceptance_consumer_replay(
    store: _ReplayStore, predecessor_bytes: bytes, replay_bytes: bytes
) -> AcceptanceConsumerReplayReceipt:
    """Require byte-identical current evidence from a real replay of the sealed cohort."""

    actual = build_acceptance_consumer_replay(store, predecessor_bytes)
    if replay_bytes != canonical_json_bytes(actual.model_dump(mode="json")):
        raise AcceptanceSelectionError("acceptance_consumer_replay_drift")
    return actual
