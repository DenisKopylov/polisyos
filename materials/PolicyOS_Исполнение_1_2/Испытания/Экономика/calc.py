#!/usr/bin/env python3
"""Estimate conditional PolicyOS service costs and price floors using only the standard library."""

from __future__ import annotations

import argparse
import json
import re
import sys
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any


class InputError(ValueError):
    """Raised when a calculator input is missing, malformed, or outside its declared range."""


ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
SIX_PLACES = Decimal("0.000001")

ROOT_KEYS = {
    "schema_version",
    "label",
    "currency",
    "foreign_currency",
    "global",
    "costs",
    "deployments",
    "scenarios",
}
GLOBAL_KEYS = {
    "target_gross_margin",
    "risk_reserve_pct",
    "labor_idle_share",
    "client_budget_cap",
    "sensitivity",
}
SENSITIVITY_KEYS = {
    "model_multiplier",
    "compute_multiplier",
    "data_price_multiplier",
    "fx_multiplier",
    "human_rate_multiplier",
    "success_probability_drop",
    "activity_multiplier",
    "volume_multiplier",
    "private_infrastructure_multiplier",
}
COST_KEYS = {
    "case_setup_hours",
    "case_setup_rate",
    "storage_per_case_month",
    "success_probability_per_attempt",
    "max_attempts",
    "per_attempt",
}
PER_ATTEMPT_KEYS = {
    "model",
    "compute",
    "data_local",
    "data_foreign_amount",
    "data_fx_rate",
    "analyst_hours",
    "analyst_rate",
    "data_prep_hours",
    "data_prep_rate",
    "reviewer_hours",
    "reviewer_rate",
    "other",
}
DEPLOYMENT_KEYS = {"shared", "private"}
SHARED_KEYS = {"fixed_contract_month", "support_hours_month", "support_rate"}
PRIVATE_KEYS = {
    "deployment_hours",
    "deployment_rate",
    "infrastructure_month",
    "ops_hours_month",
    "ops_rate",
    "support_hours_month",
    "support_rate",
}
SCENARIO_COMMON_KEYS = {
    "name",
    "mode",
    "placement",
    "cases",
    "months",
    "retention_months",
}
EVENT_KEYS = {
    "active_cases",
    "events_per_case_month",
    "recompute_share",
    "ingest_cost_per_event",
}
INTENSITY_KEYS = {
    "active_cases",
    "checks_per_case_month",
    "recompute_share",
    "screen_cost_per_check",
}


def _object(value: Any, path: str, expected_keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InputError(f"{path}: ожидается JSON-объект")
    actual = set(value)
    missing = sorted(expected_keys - actual)
    extra = sorted(actual - expected_keys)
    if missing or extra:
        parts = []
        if missing:
            parts.append("нет полей: " + ", ".join(missing))
        if extra:
            parts.append("неизвестные поля: " + ", ".join(extra))
        raise InputError(f"{path}: " + "; ".join(parts))
    return value


def _decimal(
    value: Any,
    path: str,
    *,
    minimum: Decimal | None = ZERO,
    maximum: Decimal | None = None,
    maximum_inclusive: bool = True,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise InputError(f"{path}: ожидается конечное число")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise InputError(f"{path}: ожидается конечное число") from exc
    if not number.is_finite():
        raise InputError(f"{path}: NaN и бесконечность недопустимы")
    if minimum is not None and number < minimum:
        raise InputError(f"{path}: значение меньше {minimum}")
    if maximum is not None:
        if (maximum_inclusive and number > maximum) or (
            not maximum_inclusive and number >= maximum
        ):
            relation = "не больше" if maximum_inclusive else "меньше"
            raise InputError(f"{path}: значение должно быть {relation} {maximum}")
    return number


def _integer(value: Any, path: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f"{path}: ожидается целое число")
    if value < minimum:
        raise InputError(f"{path}: значение должно быть не меньше {minimum}")
    return value


def _text(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{path}: ожидается непустая строка")
    return value.strip()


def _currency(value: Any, path: str) -> str:
    currency = _text(value, path)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise InputError(f"{path}: укажите код из трёх заглавных латинских букв")
    return currency


def _positive_or_zero_map(value: dict[str, Any], path: str, keys: set[str]) -> dict[str, Decimal]:
    raw = _object(value, path, keys)
    return {key: _decimal(raw[key], f"{path}.{key}") for key in sorted(keys)}


def validate_input(raw: Any) -> dict[str, Any]:
    """Validate the complete input document and normalize numeric fields to Decimal."""
    root = _object(raw, "$", ROOT_KEYS)
    version = _integer(root["schema_version"], "schema_version", minimum=1)
    if version != 1:
        raise InputError("schema_version: поддерживается только версия 1")
    label = _text(root["label"], "label")
    currency = _currency(root["currency"], "currency")
    foreign_currency = _currency(root["foreign_currency"], "foreign_currency")

    global_raw = _object(root["global"], "global", GLOBAL_KEYS)
    margin = _decimal(
        global_raw["target_gross_margin"],
        "global.target_gross_margin",
        maximum=ONE,
        maximum_inclusive=False,
    )
    reserve = _decimal(global_raw["risk_reserve_pct"], "global.risk_reserve_pct")
    idle_share = _decimal(
        global_raw["labor_idle_share"],
        "global.labor_idle_share",
        maximum=Decimal("0.9"),
    )
    cap_raw = global_raw["client_budget_cap"]
    cap = None if cap_raw is None else _decimal(cap_raw, "global.client_budget_cap")
    sensitivity_raw = _object(
        global_raw["sensitivity"], "global.sensitivity", SENSITIVITY_KEYS
    )
    sensitivity: dict[str, Decimal] = {}
    for key in sorted(SENSITIVITY_KEYS):
        if key == "success_probability_drop":
            sensitivity[key] = _decimal(
                sensitivity_raw[key],
                f"global.sensitivity.{key}",
                maximum=ONE,
                maximum_inclusive=False,
            )
        else:
            sensitivity[key] = _decimal(
                sensitivity_raw[key], f"global.sensitivity.{key}", minimum=Decimal("0.000001")
            )

    costs_raw = _object(root["costs"], "costs", COST_KEYS)
    costs = {
        "case_setup_hours": _decimal(costs_raw["case_setup_hours"], "costs.case_setup_hours"),
        "case_setup_rate": _decimal(costs_raw["case_setup_rate"], "costs.case_setup_rate"),
        "storage_per_case_month": _decimal(
            costs_raw["storage_per_case_month"], "costs.storage_per_case_month"
        ),
        "success_probability_per_attempt": _decimal(
            costs_raw["success_probability_per_attempt"],
            "costs.success_probability_per_attempt",
            minimum=Decimal("0.000001"),
            maximum=ONE,
        ),
        "max_attempts": _integer(costs_raw["max_attempts"], "costs.max_attempts", minimum=1),
        "per_attempt": _positive_or_zero_map(
            costs_raw["per_attempt"], "costs.per_attempt", PER_ATTEMPT_KEYS
        ),
    }
    if costs["max_attempts"] > 1_000_000:
        raise InputError("costs.max_attempts: предел — 1000000 попыток")
    if sensitivity["success_probability_drop"] >= costs["success_probability_per_attempt"]:
        raise InputError(
            "global.sensitivity.success_probability_drop должен быть меньше базовой вероятности"
        )

    deployments_raw = _object(root["deployments"], "deployments", DEPLOYMENT_KEYS)
    shared_raw = _object(deployments_raw["shared"], "deployments.shared", SHARED_KEYS)
    private_raw = _object(deployments_raw["private"], "deployments.private", PRIVATE_KEYS)
    deployments = {
        "shared": _positive_or_zero_map(shared_raw, "deployments.shared", SHARED_KEYS),
        "private": _positive_or_zero_map(private_raw, "deployments.private", PRIVATE_KEYS),
    }

    scenarios_raw = root["scenarios"]
    if not isinstance(scenarios_raw, list) or not scenarios_raw:
        raise InputError("scenarios: ожидается непустой массив")
    scenarios: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, scenario_raw in enumerate(scenarios_raw):
        prefix = f"scenarios[{index}]"
        if not isinstance(scenario_raw, dict):
            raise InputError(f"{prefix}: ожидается JSON-объект")
        mode = _text(scenario_raw.get("mode"), f"{prefix}.mode")
        if mode == "one_off":
            expected_keys = SCENARIO_COMMON_KEYS
        elif mode == "event_monitoring":
            expected_keys = SCENARIO_COMMON_KEYS | EVENT_KEYS
        elif mode == "intensity_monitoring":
            expected_keys = SCENARIO_COMMON_KEYS | INTENSITY_KEYS
        else:
            raise InputError(
                f"{prefix}.mode: допустимы one_off, event_monitoring, intensity_monitoring"
            )
        item = _object(scenario_raw, prefix, expected_keys)
        name = _text(item["name"], f"{prefix}.name")
        if name in names:
            raise InputError(f"{prefix}.name: повторяется имя {name!r}")
        names.add(name)
        placement = _text(item["placement"], f"{prefix}.placement")
        if placement not in {"shared", "private"}:
            raise InputError(f"{prefix}.placement: допустимы shared и private")
        scenario: dict[str, Any] = {
            "name": name,
            "mode": mode,
            "placement": placement,
            "cases": _integer(item["cases"], f"{prefix}.cases", minimum=1),
            "months": _integer(item["months"], f"{prefix}.months", minimum=1),
            "retention_months": _integer(
                item["retention_months"], f"{prefix}.retention_months", minimum=0
            ),
        }
        if mode == "event_monitoring":
            scenario.update(
                {
                    "active_cases": _integer(
                        item["active_cases"], f"{prefix}.active_cases", minimum=1
                    ),
                    "events_per_case_month": _decimal(
                        item["events_per_case_month"],
                        f"{prefix}.events_per_case_month",
                        minimum=Decimal("0.000001"),
                    ),
                    "recompute_share": _decimal(
                        item["recompute_share"],
                        f"{prefix}.recompute_share",
                        maximum=ONE,
                    ),
                    "ingest_cost_per_event": _decimal(
                        item["ingest_cost_per_event"],
                        f"{prefix}.ingest_cost_per_event",
                    ),
                }
            )
        elif mode == "intensity_monitoring":
            scenario.update(
                {
                    "active_cases": _integer(
                        item["active_cases"], f"{prefix}.active_cases", minimum=1
                    ),
                    "checks_per_case_month": _decimal(
                        item["checks_per_case_month"],
                        f"{prefix}.checks_per_case_month",
                        minimum=Decimal("0.000001"),
                    ),
                    "recompute_share": _decimal(
                        item["recompute_share"],
                        f"{prefix}.recompute_share",
                        maximum=ONE,
                    ),
                    "screen_cost_per_check": _decimal(
                        item["screen_cost_per_check"],
                        f"{prefix}.screen_cost_per_check",
                    ),
                }
            )
        scenarios.append(scenario)

    return {
        "schema_version": version,
        "label": label,
        "currency": currency,
        "foreign_currency": foreign_currency,
        "global": {
            "target_gross_margin": margin,
            "risk_reserve_pct": reserve,
            "labor_idle_share": idle_share,
            "client_budget_cap": cap,
            "sensitivity": sensitivity,
        },
        "costs": costs,
        "deployments": deployments,
        "scenarios": scenarios,
    }


def _effective_rate(rate: Decimal, idle_share: Decimal) -> Decimal:
    """Allocate paid idle capacity to each productive hour."""
    return rate / (ONE - idle_share)


def _run_breakdown(config: dict[str, Any]) -> dict[str, Decimal]:
    attempt = config["costs"]["per_attempt"]
    idle = config["global"]["labor_idle_share"]
    foreign_data = attempt["data_foreign_amount"] * attempt["data_fx_rate"]
    return {
        "model": attempt["model"],
        "compute": attempt["compute"],
        "local_data": attempt["data_local"],
        "foreign_data_converted": foreign_data,
        "analyst": attempt["analyst_hours"] * _effective_rate(attempt["analyst_rate"], idle),
        "data_preparation": attempt["data_prep_hours"]
        * _effective_rate(attempt["data_prep_rate"], idle),
        "review": attempt["reviewer_hours"] * _effective_rate(attempt["reviewer_rate"], idle),
        "other": attempt["other"],
    }


def _retry_metrics(config: dict[str, Any]) -> dict[str, Decimal]:
    probability = config["costs"]["success_probability_per_attempt"]
    attempts = config["costs"]["max_attempts"]
    exhausted = (ONE - probability) ** attempts
    completion = ONE - exhausted
    expected_attempts = completion / probability
    return {
        "per_attempt_success_probability": probability,
        "completion_probability_within_cap": completion,
        "exhaustion_probability": exhausted,
        "expected_attempts_per_requested_job": expected_attempts,
        "expected_extra_attempts_per_requested_job": expected_attempts - ONE,
        "max_attempts": Decimal(attempts),
    }


def _calculate_scenario(config: dict[str, Any], scenario: dict[str, Any]) -> dict[str, Any]:
    currency = config["currency"]
    global_inputs = config["global"]
    costs = config["costs"]
    mode = scenario["mode"]
    placement = scenario["placement"]
    retries = _retry_metrics(config)
    completion = retries["completion_probability_within_cap"]
    expected_attempts = retries["expected_attempts_per_requested_job"]
    run_breakdown = _run_breakdown(config)
    run_cost = sum(run_breakdown.values(), ZERO)
    case_setup_rate = _effective_rate(costs["case_setup_rate"], global_inputs["labor_idle_share"])
    case_setup_per_case = costs["case_setup_hours"] * case_setup_rate
    target_cases = Decimal(scenario["cases"])

    # A target count means accepted initial outputs. Costs of exhausted jobs are included.
    initial_setup_cost = target_cases * case_setup_per_case / completion
    initial_run_cost = target_cases * run_cost * expected_attempts / completion
    private = config["deployments"]["private"]
    shared = config["deployments"]["shared"]
    private_setup_cost = ZERO
    if placement == "private":
        private_setup_cost = private["deployment_hours"] * _effective_rate(
            private["deployment_rate"], global_inputs["labor_idle_share"]
        )

    raw_triggers = ZERO
    triggered_recomputations = ZERO
    expected_successful_updates = ZERO
    ingest_or_screen_cost = ZERO
    update_run_cost = ZERO
    variable_cost_per_check_or_event: Decimal | None = None
    if mode == "event_monitoring":
        raw_triggers = (
            Decimal(scenario["active_cases"])
            * Decimal(scenario["months"])
            * scenario["events_per_case_month"]
        )
        triggered_recomputations = raw_triggers * scenario["recompute_share"]
        ingest_or_screen_cost = raw_triggers * scenario["ingest_cost_per_event"]
        update_run_cost = triggered_recomputations * run_cost * expected_attempts
        expected_successful_updates = triggered_recomputations * completion
        variable_cost_per_check_or_event = (
            scenario["ingest_cost_per_event"]
            + scenario["recompute_share"] * run_cost * expected_attempts
        )
    elif mode == "intensity_monitoring":
        raw_triggers = (
            Decimal(scenario["active_cases"])
            * Decimal(scenario["months"])
            * scenario["checks_per_case_month"]
        )
        triggered_recomputations = raw_triggers * scenario["recompute_share"]
        ingest_or_screen_cost = raw_triggers * scenario["screen_cost_per_check"]
        update_run_cost = triggered_recomputations * run_cost * expected_attempts
        expected_successful_updates = triggered_recomputations * completion
        variable_cost_per_check_or_event = (
            scenario["screen_cost_per_check"]
            + scenario["recompute_share"] * run_cost * expected_attempts
        )

    if mode == "one_off":
        # A one-off result incurs no background service or recurring deployment charge.
        recurring_deployment_cost = ZERO
    elif placement == "shared":
        shared_rate = _effective_rate(shared["support_rate"], global_inputs["labor_idle_share"])
        recurring_deployment_cost = Decimal(scenario["months"]) * (
            shared["fixed_contract_month"] + shared["support_hours_month"] * shared_rate
        )
    else:
        private_ops_rate = _effective_rate(private["ops_rate"], global_inputs["labor_idle_share"])
        private_support_rate = _effective_rate(
            private["support_rate"], global_inputs["labor_idle_share"]
        )
        recurring_deployment_cost = Decimal(scenario["months"]) * (
            private["infrastructure_month"]
            + private["ops_hours_month"] * private_ops_rate
            + private["support_hours_month"] * private_support_rate
        )

    storage_units = (
        Decimal(scenario["cases"])
        if mode == "one_off"
        else Decimal(scenario["active_cases"])
    )
    storage_months = (
        scenario["retention_months"]
        if mode == "one_off"
        else max(scenario["months"], scenario["retention_months"])
    )
    storage_cost = (
        storage_units
        * Decimal(storage_months)
        * costs["storage_per_case_month"]
    )
    initial_delivery_cost = initial_setup_cost + initial_run_cost
    monitoring_activity_cost = ingest_or_screen_cost + update_run_cost
    service_period_cost = monitoring_activity_cost + recurring_deployment_cost
    total_cost = initial_delivery_cost + private_setup_cost + service_period_cost + storage_cost

    reserve = global_inputs["risk_reserve_pct"]
    margin = global_inputs["target_gross_margin"]
    risk_reserve = total_cost * reserve
    risk_adjusted_cost = total_cost + risk_reserve
    price_factor = (ONE + reserve) / (ONE - margin)
    contract_price = risk_adjusted_cost / (ONE - margin)
    initial_fee = initial_delivery_cost * price_factor
    private_setup_fee = private_setup_cost * price_factor
    service_fee = service_period_cost * price_factor
    storage_fee = storage_cost * price_factor
    expected_outputs = target_cases + expected_successful_updates
    active_case_months = (
        Decimal(scenario["active_cases"]) * Decimal(scenario["months"])
        if mode != "one_off"
        else ZERO
    )
    client_cap = global_inputs["client_budget_cap"]
    within_budget = None if client_cap is None else contract_price <= client_cap
    over_budget_by = ZERO if client_cap is None else max(ZERO, contract_price - client_cap)
    cap_cost_limit = (
        None if client_cap is None else client_cap * (ONE - margin) / (ONE + reserve)
    )
    realized_margin = None if contract_price == ZERO else ONE - total_cost / contract_price
    margin_if_reserve_spent = None if contract_price == ZERO else ONE - risk_adjusted_cost / contract_price

    output: dict[str, Any] = {
        "name": scenario["name"],
        "mode": mode,
        "placement": placement,
        "billing_basis": {
            "one_off": "разовый объём cases с целью получить указанное число принятых результатов",
            "event_monitoring": "период months для active_cases с учётом ожидаемого числа событий",
            "intensity_monitoring": "период months для active_cases с учётом указанной частоты проверок",
        }[mode],
        "currency": currency,
        "inputs_are_conditional": True,
        "initial_target_deliveries": scenario["cases"],
        "active_case_months": _number(active_case_months),
        "retry_model": {
            **{key: _number(value) for key, value in retries.items() if key != "max_attempts"},
            "max_attempts": int(retries["max_attempts"]),
            "expected_requested_jobs_for_initial_target": _number(target_cases / completion),
        },
        "per_attempt_cost": {
            "components": {key: _money(value) for key, value in run_breakdown.items()},
            "total": _money(run_cost),
            "case_setup_cost_per_requested_job": _money(case_setup_per_case),
            "labor_idle_share": _number(global_inputs["labor_idle_share"]),
        },
        "monitoring": {
            "raw_events_or_checks": _number(raw_triggers),
            "recompute_candidates": _number(triggered_recomputations),
            "expected_successful_updates": _number(expected_successful_updates),
            "expected_unsuccessful_updates": _number(
                triggered_recomputations - expected_successful_updates
            ),
            "ingest_or_screen_cost": _money(ingest_or_screen_cost),
            "recomputation_cost": _money(update_run_cost),
            "marginal_cost_per_event_or_check": (
                None
                if variable_cost_per_check_or_event is None
                else _money(variable_cost_per_check_or_event)
            ),
            "marginal_price_per_event_or_check": (
                None
                if variable_cost_per_check_or_event is None
                else _money(variable_cost_per_check_or_event * price_factor)
            ),
        },
        "costs": {
            "initial_delivery": _money(initial_delivery_cost),
            "private_deployment_setup": _money(private_setup_cost),
            "monitoring_activity": _money(monitoring_activity_cost),
            "deployment_and_service_support": _money(recurring_deployment_cost),
            "storage": _money(storage_cost),
            "total_before_reserve": _money(total_cost),
            "contingency_reserve": _money(risk_reserve),
            "risk_adjusted_cost": _money(risk_adjusted_cost),
            "storage_months_charged": storage_months,
        },
        "price": {
            "target_gross_margin": _number(margin),
            "gross_margin_if_reserve_is_fully_spent": _number(margin_if_reserve_spent),
            "gross_margin_if_reserve_is_unused": _number(realized_margin),
            "initial_delivery_fee_floor": _money(initial_fee),
            "private_setup_fee_floor": _money(private_setup_fee),
            "service_period_fee_floor": _money(service_fee),
            "storage_fee_total_floor": _money(storage_fee),
            "contract_price_floor": _money(contract_price),
            "monthly_service_fee_floor": (
                _money(service_fee / Decimal(scenario["months"]))
                if mode != "one_off"
                else None
            ),
            "allocated_price_per_initial_delivery": _money(contract_price / target_cases),
            "allocated_price_per_expected_completed_output": (
                None if expected_outputs == ZERO else _money(contract_price / expected_outputs)
            ),
            "allocated_price_per_active_case_month": (
                None
                if active_case_months == ZERO
                else _money(contract_price / active_case_months)
            ),
        },
        "budget_guard": {
            "client_budget_cap": None if client_cap is None else _money(client_cap),
            "max_modeled_cost_at_cap": None if cap_cost_limit is None else _money(cap_cost_limit),
            "contract_price_within_cap": within_budget,
            "price_over_cap": None if client_cap is None else _money(over_budget_by),
            "action_if_cap_is_reached": "остановить новые платные операции и запросить согласование",
            "enforced_by_calculator": False,
        },
        "sensitivity": [],
        "limitations": [
            "Значения — условные входы; расчёт не является рыночной котировкой или обещанием эффекта.",
            "Ожидаемые события и проверки не являются прогнозом хвоста распределения; отдельный стресс-предел задаёт заказчик.",
            "Резерв — введённый пользователем процент, а не оценка вероятности убытка.",
            "Калькулятор не измеряет производительность продукта, спрос, качество решения или допустимость рекомендации.",
            "Бюджетный предел только сигнализирует о превышении; технический запрет расходов находится вне этого планировщика.",
        ],
    }
    return output


def _number(value: Decimal) -> float:
    return float(value.quantize(SIX_PLACES, rounding=ROUND_HALF_UP))


def _money(value: Decimal) -> float:
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _apply_stress(config: dict[str, Any], scenario: dict[str, Any], axis: str) -> tuple[dict[str, Any], dict[str, Any]]:
    stressed = deepcopy(config)
    stressed_scenario = deepcopy(scenario)
    settings = config["global"]["sensitivity"]
    changes: dict[str, Any] = {}
    costs = stressed["costs"]
    attempt = costs["per_attempt"]
    if axis == "model_multiplier":
        attempt["model"] *= settings[axis]
    elif axis == "compute_multiplier":
        attempt["compute"] *= settings[axis]
    elif axis == "data_price_multiplier":
        attempt["data_local"] *= settings[axis]
        attempt["data_foreign_amount"] *= settings[axis]
    elif axis == "fx_multiplier":
        attempt["data_fx_rate"] *= settings[axis]
    elif axis == "human_rate_multiplier":
        for key in ("analyst_rate", "data_prep_rate", "reviewer_rate"):
            attempt[key] *= settings[axis]
        costs["case_setup_rate"] *= settings[axis]
        for key in ("support_rate", "ops_rate", "deployment_rate"):
            stressed["deployments"]["private"][key] *= settings[axis]
        stressed["deployments"]["shared"]["support_rate"] *= settings[axis]
    elif axis == "success_probability_drop":
        costs["success_probability_per_attempt"] -= settings[axis]
    elif axis == "activity_multiplier":
        if stressed_scenario["mode"] == "event_monitoring":
            stressed_scenario["events_per_case_month"] *= settings[axis]
        elif stressed_scenario["mode"] == "intensity_monitoring":
            stressed_scenario["checks_per_case_month"] *= settings[axis]
    elif axis == "volume_multiplier":
        multiplier = settings[axis]
        stressed_scenario["cases"] = max(
            1, int((Decimal(stressed_scenario["cases"]) * multiplier).to_integral_value())
        )
        if stressed_scenario["mode"] != "one_off":
            stressed_scenario["active_cases"] = max(
                1,
                int(
                    (Decimal(stressed_scenario["active_cases"]) * multiplier).to_integral_value()
                ),
            )
    elif axis == "private_infrastructure_multiplier":
        stressed["deployments"]["private"]["infrastructure_month"] *= settings[axis]

    setting_value = settings[axis]
    if axis == "success_probability_drop":
        changes[axis] = {"percentage_points_down": _number(setting_value)}
    elif axis == "volume_multiplier":
        changes[axis] = {
            "multiplier": _number(setting_value),
            "capacity_step_assumed": False,
        }
    else:
        changes[axis] = {"multiplier": _number(setting_value)}
    return stressed, {"scenario": stressed_scenario, "changes": changes}


def calculate(raw: Any) -> dict[str, Any]:
    """Calculate conditional cost, price-floor, budget, and sensitivity outputs."""
    config = validate_input(raw)
    scenarios_output: list[dict[str, Any]] = []
    for scenario in config["scenarios"]:
        base = _calculate_scenario(config, scenario)
        sensitivity_rows = []
        for axis in sorted(SENSITIVITY_KEYS):
            stressed_config, details = _apply_stress(config, scenario, axis)
            stressed_result = _calculate_scenario(stressed_config, details["scenario"])
            base_cost = Decimal(str(base["costs"]["total_before_reserve"]))
            stressed_cost = Decimal(str(stressed_result["costs"]["total_before_reserve"]))
            base_price = Decimal(str(base["price"]["contract_price_floor"]))
            stressed_price = Decimal(str(stressed_result["price"]["contract_price_floor"]))
            sensitivity_rows.append(
                {
                    "axis": axis,
                    "change": details["changes"][axis],
                    "stressed_total_cost": _money(stressed_cost),
                    "delta_total_cost": _money(stressed_cost - base_cost),
                    "stressed_contract_price_floor": _money(stressed_price),
                    "delta_contract_price_floor": _money(stressed_price - base_price),
                    "within_client_budget_cap": stressed_result["budget_guard"][
                        "contract_price_within_cap"
                    ],
                }
            )
        base["sensitivity"] = sensitivity_rows
        scenarios_output.append(base)

    return {
        "schema_version": 1,
        "artifact_status": "conditional_simulation_only",
        "label": config["label"],
        "currency": config["currency"],
        "foreign_currency": config["foreign_currency"],
        "all_inputs_are_user_supplied": True,
        "pricing_rule": "(modeled_cost * (1 + risk_reserve_pct)) / (1 - target_gross_margin)",
        "global_assumptions": {
            "target_gross_margin": _number(config["global"]["target_gross_margin"]),
            "risk_reserve_pct": _number(config["global"]["risk_reserve_pct"]),
            "labor_idle_share": _number(config["global"]["labor_idle_share"]),
            "client_budget_cap": (
                None
                if config["global"]["client_budget_cap"] is None
                else _money(config["global"]["client_budget_cap"])
            ),
        },
        "scenarios": scenarios_output,
        "authority_note": "Результат — кандидат для внутреннего расчёта, не тариф, обязательство или разрешение на публикацию.",
    }


def load_input(path: str | Path) -> dict[str, Any]:
    """Read a JSON input file with decimal-safe parsing and reject nonstandard constants."""
    input_path = Path(path)
    try:
        text = input_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"не удалось прочитать {input_path}: {exc}") from exc

    def reject_constant(value: str) -> None:
        raise InputError(f"недопустимая константа JSON: {value}")

    try:
        return json.loads(text, parse_float=Decimal, parse_constant=reject_constant)
    except json.JSONDecodeError as exc:
        raise InputError(f"ошибка JSON в {input_path}: {exc}") from exc


def write_output(result: dict[str, Any], path: str | Path) -> None:
    """Write a deterministic, readable JSON artifact."""
    Path(path).write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    """Run the offline calculator from a JSON file."""
    parser = argparse.ArgumentParser(description="Офлайн-калькулятор условной экономики PolicyOS")
    parser.add_argument("input", help="JSON с явно введёнными предположениями")
    parser.add_argument("--output", help="путь для JSON результата; без флага печать в stdout")
    args = parser.parse_args(argv)
    try:
        result = calculate(load_input(args.input))
        if args.output:
            write_output(result, args.output)
        else:
            sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            sys.stdout.write("\n")
    except InputError as exc:
        sys.stderr.write(f"Ошибка входа: {exc}\n")
        return 2
    except OSError as exc:
        sys.stderr.write(f"Ошибка записи: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
