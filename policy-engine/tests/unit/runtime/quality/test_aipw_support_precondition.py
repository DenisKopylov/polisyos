"""Exercise the selected method's comparison resolution at precondition replay."""

from __future__ import annotations

from polisyos.foundry.methods.catalog.causal.diagnostics import PositivityDiagnostic
from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator
from polisyos.runtime.quality import generation_cycle


def test_selected_joint_resolution_survives_checker_parameter_binding() -> None:
    groups = [[0, 0], [0, 1], [1, 0], [1, 1]]
    state = {
        "X": [row for row in groups for _ in range(32)],
        "treatment": [0, 1] * 48 + [1] * 32,
    }
    method_fqn = AIPWEstimator.signature.fqn

    def replay(method_params: dict[str, object]) -> dict:
        return generation_cycle._value_method_precondition_report_replay(
            checker_class=PositivityDiagnostic,
            checker_state=state,
            checker_parameters=generation_cycle._value_method_precondition_checker_parameters(
                method_fqn=method_fqn,
                method_parameters=method_params,
            ),
        )

    marginal = replay({})
    joint = replay({"support_strata_columns": [0, 1]})

    assert generation_cycle._value_method_precondition_status(marginal) == "satisfied"
    assert generation_cycle._value_method_precondition_status(joint) == "violated"
    assert joint["observed_treatment_support"]["resolution"] == "declared_joint"
    assert joint["observed_treatment_support"]["strata"][-1]["n_control"] == 0
