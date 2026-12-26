export type VisualRunDiagnosticFacts = {
  browser: "not_observed" | "ready" | "unavailable";
  fixture: "not_observed" | "ready" | "unavailable";
  dashboard: "not_observed" | "ready" | "unavailable";
  data: {
    state: "not_observed" | "no_response" | "response";
    http_status?: number;
    contract_valid?: boolean;
  };
  render: "not_checked" | "visible" | "missing";
  client_error_count: number;
};

export type VisualRunDiagnosticResult =
  | {
      classification: "environment_unverified";
      phase: "browser" | "fixture" | "dashboard";
    }
  | {
      classification: "data_unverified";
      phase: "data";
      reason: "response_not_observed" | "http_failure" | "contract_invalid";
    }
  | {
      classification: "render_defect";
      phase: "render";
      reason: "surface_missing" | "client_exception";
    }
  | {
      classification: "surface_observed";
      phase: "complete";
    }
  | {
      classification: "not_established";
      phase: "render";
    };

export function createVisualRunDiagnosticFacts(): VisualRunDiagnosticFacts {
  return {
    browser: "not_observed",
    fixture: "not_observed",
    dashboard: "not_observed",
    data: { state: "not_observed" },
    render: "not_checked",
    client_error_count: 0,
  };
}

/** Classify only observations made by the current browser-check attempt. */
export function classifyVisualRunDiagnostic(
  facts: VisualRunDiagnosticFacts,
): VisualRunDiagnosticResult {
  if (facts.browser !== "ready") {
    return { classification: "environment_unverified", phase: "browser" };
  }
  if (facts.fixture !== "ready") {
    return { classification: "environment_unverified", phase: "fixture" };
  }
  if (facts.dashboard !== "ready") {
    return { classification: "environment_unverified", phase: "dashboard" };
  }
  if (
    facts.data.state !== "response" ||
    typeof facts.data.http_status !== "number"
  ) {
    return {
      classification: "data_unverified",
      phase: "data",
      reason: "response_not_observed",
    };
  }
  if (facts.data.http_status < 200 || facts.data.http_status >= 300) {
    return {
      classification: "data_unverified",
      phase: "data",
      reason: "http_failure",
    };
  }
  if (facts.data.contract_valid !== true) {
    return {
      classification: "data_unverified",
      phase: "data",
      reason: "contract_invalid",
    };
  }
  if (facts.render === "missing") {
    return {
      classification: "render_defect",
      phase: "render",
      reason: "surface_missing",
    };
  }
  if (facts.client_error_count > 0) {
    return {
      classification: "render_defect",
      phase: "render",
      reason: "client_exception",
    };
  }
  if (facts.render !== "visible") {
    return { classification: "not_established", phase: "render" };
  }
  return { classification: "surface_observed", phase: "complete" };
}
