"""Small semantic checks and drift verification for the conditional calculator artifact."""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from calc import InputError, calculate, load_input


ROOT = Path(__file__).resolve().parent
EXAMPLES = ROOT / "примеры"
COMPARISON_INPUT = EXAMPLES / "сравнение-условное.json"
COMPARISON_OUTPUT = EXAMPLES / "результат-условный-пример.json"


def result_matches(expected: dict[str, Any], observed: Any) -> bool:
    """Return whether an output artifact is exactly the result of the current calculator."""
    return isinstance(observed, dict) and expected == observed


def simple_input() -> dict[str, Any]:
    """Build a one-case fixture with only model cost left nonzero."""
    document = load_input(EXAMPLES / "разовый-условный.json")
    document["label"] = "малый арифметический пример"
    document["currency"] = "EUR"
    document["foreign_currency"] = "EUR"
    document["global"]["target_gross_margin"] = 0.2
    document["global"]["risk_reserve_pct"] = 0.1
    document["global"]["labor_idle_share"] = 0
    document["global"]["client_budget_cap"] = None
    document["costs"]["case_setup_hours"] = 0
    document["costs"]["case_setup_rate"] = 0
    document["costs"]["storage_per_case_month"] = 0
    document["costs"]["success_probability_per_attempt"] = 1
    document["costs"]["max_attempts"] = 1
    attempt = document["costs"]["per_attempt"]
    for key in attempt:
        attempt[key] = 0
    attempt["model"] = 10
    document["deployments"]["shared"] = {
        "fixed_contract_month": 0,
        "support_hours_month": 0,
        "support_rate": 0,
    }
    document["deployments"]["private"] = {
        "deployment_hours": 0,
        "deployment_rate": 0,
        "infrastructure_month": 0,
        "ops_hours_month": 0,
        "ops_rate": 0,
        "support_hours_month": 0,
        "support_rate": 0,
    }
    document["scenarios"] = [
        {
            "name": "арифметическая проверка",
            "mode": "one_off",
            "placement": "shared",
            "cases": 1,
            "months": 1,
            "retention_months": 0,
        }
    ]
    return document


class CalculatorChecks(unittest.TestCase):
    """Exercise the normal path, negative path, and calculator properties on small inputs."""

    def test_generated_output_matches_live_calculation(self) -> None:
        expected = calculate(load_input(COMPARISON_INPUT))
        observed = json.loads(COMPARISON_OUTPUT.read_text(encoding="utf-8"))
        self.assertTrue(result_matches(expected, observed))

    def test_drift_check_rejects_a_corrupted_price(self) -> None:
        expected = calculate(load_input(COMPARISON_INPUT))
        corrupted = copy.deepcopy(expected)
        corrupted["scenarios"][0]["price"]["contract_price_floor"] += 0.01
        self.assertFalse(result_matches(expected, corrupted))

    def test_price_formula_on_a_small_known_case(self) -> None:
        result = calculate(simple_input())
        scenario = result["scenarios"][0]
        self.assertEqual(scenario["costs"]["total_before_reserve"], 10.0)
        self.assertEqual(scenario["costs"]["contingency_reserve"], 1.0)
        self.assertEqual(scenario["price"]["contract_price_floor"], 13.75)
        self.assertEqual(scenario["retry_model"]["completion_probability_within_cap"], 1.0)

    def test_one_off_mode_has_no_background_monitoring_or_monthly_service_cost(self) -> None:
        document = simple_input()
        document["deployments"]["shared"] = {
            "fixed_contract_month": 100,
            "support_hours_month": 4,
            "support_rate": 50,
        }
        scenario = calculate(document)["scenarios"][0]
        self.assertEqual(scenario["monitoring"]["raw_events_or_checks"], 0)
        self.assertEqual(scenario["costs"]["monitoring_activity"], 0)
        self.assertEqual(scenario["costs"]["deployment_and_service_support"], 0)

    def test_capped_retries_include_exhausted_jobs_in_cost(self) -> None:
        document = simple_input()
        document["costs"]["success_probability_per_attempt"] = 0.5
        document["costs"]["max_attempts"] = 2
        scenario = calculate(document)["scenarios"][0]
        self.assertEqual(scenario["retry_model"]["expected_attempts_per_requested_job"], 1.5)
        self.assertEqual(scenario["retry_model"]["completion_probability_within_cap"], 0.75)
        self.assertEqual(scenario["retry_model"]["exhaustion_probability"], 0.25)
        self.assertEqual(scenario["costs"]["total_before_reserve"], 20.0)

    def test_each_monitoring_mode_uses_the_common_cost_and_price_path(self) -> None:
        result = calculate(load_input(COMPARISON_INPUT))
        modes = {item["mode"] for item in result["scenarios"]}
        self.assertEqual(modes, {"one_off", "event_monitoring", "intensity_monitoring"})
        for item in result["scenarios"]:
            self.assertGreaterEqual(item["costs"]["total_before_reserve"], 0)
            self.assertGreaterEqual(item["price"]["contract_price_floor"], 0)
        by_name = {item["name"]: item for item in result["scenarios"]}
        event = by_name["Мониторинг событий, общее размещение"]
        intensity = by_name["Проверки интенсивности, общее размещение"]
        self.assertGreater(event["monitoring"]["raw_events_or_checks"], 0)
        self.assertGreater(intensity["monitoring"]["raw_events_or_checks"], 0)
        self.assertIsNotNone(event["monitoring"]["marginal_price_per_event_or_check"])
        self.assertIsNotNone(intensity["monitoring"]["marginal_price_per_event_or_check"])

    def test_private_placement_has_separate_install_and_recurring_costs(self) -> None:
        result = calculate(load_input(COMPARISON_INPUT))
        by_name = {item["name"]: item for item in result["scenarios"]}
        shared = by_name["Мониторинг событий, общее размещение"]
        private = by_name["Мониторинг событий, частное размещение"]
        self.assertEqual(shared["costs"]["private_deployment_setup"], 0)
        self.assertGreater(private["costs"]["private_deployment_setup"], 0)
        self.assertGreater(
            private["costs"]["deployment_and_service_support"],
            shared["costs"]["deployment_and_service_support"],
        )

    def test_input_change_changes_price_and_budget_result(self) -> None:
        document = load_input(COMPARISON_INPUT)
        base = calculate(document)
        changed = copy.deepcopy(document)
        changed["costs"]["per_attempt"]["data_local"] *= 2
        changed_result = calculate(changed)
        base_price = base["scenarios"][1]["price"]["contract_price_floor"]
        changed_price = changed_result["scenarios"][1]["price"]["contract_price_floor"]
        self.assertGreater(changed_price, base_price)
        self.assertEqual(
            changed_result["scenarios"][1]["budget_guard"]["contract_price_within_cap"],
            changed_result["scenarios"][1]["price"]["contract_price_floor"]
            <= changed_result["global_assumptions"]["client_budget_cap"],
        )

    def test_sensitivity_reports_cost_and_price_changes(self) -> None:
        result = calculate(load_input(COMPARISON_INPUT))
        event = result["scenarios"][1]
        by_axis = {row["axis"]: row for row in event["sensitivity"]}
        self.assertGreater(by_axis["data_price_multiplier"]["delta_total_cost"], 0)
        self.assertGreater(by_axis["fx_multiplier"]["delta_total_cost"], 0)
        self.assertGreater(by_axis["activity_multiplier"]["delta_total_cost"], 0)
        self.assertGreater(by_axis["success_probability_drop"]["delta_total_cost"], 0)

    def test_invalid_negative_direct_cost_is_rejected(self) -> None:
        document = load_input(COMPARISON_INPUT)
        document["costs"]["per_attempt"]["model"] = -0.01
        with self.assertRaises(InputError):
            calculate(document)


if __name__ == "__main__":
    unittest.main(verbosity=2)
