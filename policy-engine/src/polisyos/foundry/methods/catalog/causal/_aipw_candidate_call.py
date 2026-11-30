"""Validate parameters for the canonical AIPW candidate call."""

from __future__ import annotations

from collections.abc import Mapping

from .protocols import HTEObservationalData
from .treatment_effects import AIPWEstimator, _is_supported_aipw_confidence_level


def validate_aipw_candidate_call_parameters(
    *,
    panel: HTEObservationalData,
    params: Mapping[str, object],
    seed: int,
) -> None:
    """Prepare the AIPW NumPy call and check its native confidence level.

    Args:
        panel: Observational data already selected by the caller.
        params: Method parameters to resolve against the AIPW signature.
        seed: Selected seed for the NumPy call.

    Raises:
        ValueError: If the call cannot be prepared or the interval is unsupported.
    """
    from polisyos.foundry.methods.backends import NumpyRunner

    prepared = NumpyRunner().prepare_call(
        method_class=AIPWEstimator,
        signature=AIPWEstimator.signature,
        state={"outcome": panel.outcome, "treatment": panel.treatment, "X": panel.covariates},
        params=params,
        seed=seed,
    )
    if not _is_supported_aipw_confidence_level(prepared.resolved_params.get("confidence_level")):
        raise ValueError("aipw_candidate_confidence_level_unsupported")
