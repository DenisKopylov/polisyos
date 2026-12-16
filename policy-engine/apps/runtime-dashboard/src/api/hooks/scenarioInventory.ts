import type { ScenarioListPayload } from "../validators";

export type ScenarioInventoryState =
  | { kind: "pending" }
  | { kind: "empty" }
  | { kind: "error" }
  | { kind: "available" };

const inventoryLabels = {
  pending: "shared.ui.counterfactual.loadingScenarios",
  empty: "shared.ui.counterfactual.noScenarioSupport",
  error: "shared.ui.counterfactual.scenarioLoadError",
  available: "shared.ui.counterfactual.scenarioInventoryAvailable",
} as const satisfies Record<ScenarioInventoryState["kind"], string>;

export function scenarioInventoryMessageKey(
  state: ScenarioInventoryState,
): (typeof inventoryLabels)[ScenarioInventoryState["kind"]] {
  return inventoryLabels[state.kind];
}

type InventoryQuery = {
  data: ScenarioListPayload | undefined;
  isPending: boolean;
  isError: boolean;
};

type ScenarioInventory = {
  inventoryState: ScenarioInventoryState;
  scenarios: NonNullable<ScenarioListPayload["scenarios"]>;
};

export function resolveScenarioInventory(
  runId: string,
  query: InventoryQuery,
): ScenarioInventory {
  if (query.isPending) {
    return { inventoryState: { kind: "pending" }, scenarios: [] };
  }
  const response = query.data;
  if (
    query.isError ||
    response?.run_id !== runId ||
    !Array.isArray(response.scenarios)
  ) {
    return { inventoryState: { kind: "error" }, scenarios: [] };
  }
  if (response.scenarios.length === 0) {
    return { inventoryState: { kind: "empty" }, scenarios: [] };
  }
  const scenarios = response.scenarios.filter(
    (scenario) => scenario.baseline_run_id === runId,
  );
  return {
    inventoryState:
      scenarios.length > 0 ? { kind: "available" } : { kind: "error" },
    scenarios,
  };
}
