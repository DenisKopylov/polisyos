"""Cross-fitting controls reach the estimators that own the held-out fit."""

import pytest

from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
    EstimationStrategy,
    compile_estimand,
)
from polisyos.ir.analytics.estimand import (
    ConditionalInterventionNode,
    StochasticInterventionNode,
    StochasticPolicy,
    make_backdoor_estimand,
)
from polisyos.ir.analytics.evidence_bundle import ProofStep


@pytest.mark.parametrize(
    ("n_obs", "covariates", "use_cross_fitting", "method", "n_folds", "fold_key", "seed_key"),
    [
        (200, 2, True, "causal.treatment_effects.aipw", 2, "crossfit_folds", "random_seed"),
        (500, 2, True, "causal.treatment_effects.aipw", 5, "crossfit_folds", "random_seed"),
        (200, 2, False, "causal.treatment_effects.aipw", 5, "crossfit_folds", "random_seed"),
        (500, 6, True, "causal.hte.double_ml", 5, "cv_folds", "random_state"),
        (500, 6, False, "causal.hte.double_ml", 3, "cv_folds", "random_state"),
    ],
)
def test_native_cross_fit_policy(
    n_obs: int,
    covariates: int,
    use_cross_fitting: bool,
    method: str,
    n_folds: int,
    fold_key: str,
    seed_key: str,
) -> None:
    ast = make_backdoor_estimand(
        treatment="T",
        outcome="Y",
        adjustment_set=tuple(f"Z{i}" for i in range(covariates)),
    )
    recommendation, graph = compile_estimand(
        ast, run_id="compiled-fit", n_obs=n_obs, use_cross_fitting=use_cross_fitting, cf_seed=91
    )
    estimator = next(node for node in graph.nodes if node.method_fqn == method)
    positivity = next(
        node for node in graph.nodes if node.method_fqn == "causal.diagnostics.positivity_check"
    )
    assert recommendation.primary_method_fqn == f"{method}@1.0.0"
    assert estimator.depends_on == (positivity.node_id,)
    assert estimator.params.get(seed_key) == (91 if use_cross_fitting else None)
    assert estimator.params[fold_key] == graph.total_folds == n_folds
    assert not graph.nuisance_schedule
    assert all(node.method_fqn != "causal.compiler.fold_aggregator" for node in graph.nodes)


def test_small_backdoor_keeps_plugin_choice() -> None:
    ast = make_backdoor_estimand(treatment="T", outcome="Y", adjustment_set=("Z",))
    recommendation, graph = compile_estimand(ast, run_id="small", n_obs=50)
    assert recommendation.strategy is EstimationStrategy.PLUG_IN
    assert graph.total_folds == 1


def test_conditional_aipw_requires_a_bound_stratum_for_estimation() -> None:
    ast = make_backdoor_estimand(treatment="T", outcome="Y", adjustment_set=("Z",))
    conditional = ast.model_copy(
        update={
            "root": ConditionalInterventionNode(
                treatment="T", outcome="Y", condition_vars=("Z",), inner_do_node=ast.root
            )
        }
    )
    _, graph = compile_estimand(conditional, run_id="conditional", n_obs=500)
    assert graph.warnings == ("conditional_aipw_requires_bound_stratum",)
    assert graph.total_folds == 1
    assert [node.method_fqn for node in graph.nodes] == ["causal.diagnostics.positivity_check"]


def test_policy_aipw_does_not_inherit_scalar_aipw_cross_fit_controls() -> None:
    ast = make_backdoor_estimand(treatment="T", outcome="Y", adjustment_set=("Z",))
    policy = ast.model_copy(
        update={
            "root": StochasticInterventionNode(
                treatment_var="T",
                policy=StochasticPolicy(policy_type="soft", policy_expr="treat_all"),
                inner_do_node=ast.root,
                integration_var="T",
            )
        }
    )
    recommendation, graph = compile_estimand(policy, run_id="policy", n_obs=200)
    assert recommendation.primary_method_fqn == "causal.stochastic.policy_aipw@1.0.0"
    assert not recommendation.requires_cross_fitting
    assert graph.total_folds == 1
    assert all("crossfit_folds" not in node.params for node in graph.nodes)


def test_native_fit_compilation_retains_run_and_identification() -> None:
    ast = make_backdoor_estimand(treatment="T", outcome="Y", adjustment_set=("Z",))
    proof_step = ProofStep(
        rule_name="TEST",
        description="Identification provenance",
        variables_affected=("T",),
        graph_subset="G",
    )
    _, graph = compile_estimand(ast, run_id="compiled-fit", n_obs=500, proof_steps=(proof_step,))
    assert graph.run_id == "compiled-fit"
    assert graph.proof_steps == (proof_step,)
