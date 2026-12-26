import { describe, expect, it } from "vitest";

import {
  classifyVisualRunDiagnostic,
  createVisualRunDiagnosticFacts,
  type VisualRunDiagnosticFacts,
} from "./visualRunDiagnostic";

function readyFacts(): VisualRunDiagnosticFacts {
  return {
    browser: "ready",
    fixture: "ready",
    dashboard: "ready",
    data: { state: "response", http_status: 200, contract_valid: true },
    render: "visible",
    client_error_count: 0,
  };
}

describe("visual run diagnostic", () => {
  it("reports browser startup as unverified until a page is available", () => {
    expect(
      classifyVisualRunDiagnostic(createVisualRunDiagnosticFacts()),
    ).toEqual({ classification: "environment_unverified", phase: "browser" });
  });

  it("keeps unavailable fixture and dashboard setup distinct", () => {
    const facts = readyFacts();
    facts.fixture = "unavailable";
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "environment_unverified",
      phase: "fixture",
    });

    facts.fixture = "ready";
    facts.dashboard = "unavailable";
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "environment_unverified",
      phase: "dashboard",
    });
  });

  it("distinguishes an API response failure from a render failure", () => {
    const facts = readyFacts();
    facts.data.http_status = 503;
    facts.render = "missing";
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "data_unverified",
      phase: "data",
      reason: "http_failure",
    });
  });

  it("marks an unobserved API response as data unverified", () => {
    const facts = readyFacts();
    facts.data = { state: "no_response" };
    facts.render = "missing";
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "data_unverified",
      phase: "data",
      reason: "response_not_observed",
    });
  });

  it("reports a malformed API payload as data unverified", () => {
    const facts = readyFacts();
    facts.data.contract_valid = false;
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "data_unverified",
      phase: "data",
      reason: "contract_invalid",
    });
  });

  it("reports missing UI and client exceptions as render defects", () => {
    const missingSurface = readyFacts();
    missingSurface.render = "missing";
    expect(classifyVisualRunDiagnostic(missingSurface)).toEqual({
      classification: "render_defect",
      phase: "render",
      reason: "surface_missing",
    });

    const clientException = readyFacts();
    clientException.client_error_count = 1;
    expect(classifyVisualRunDiagnostic(clientException)).toEqual({
      classification: "render_defect",
      phase: "render",
      reason: "client_exception",
    });
  });

  it("does not claim a successful surface before visibility is observed", () => {
    const facts = readyFacts();
    facts.render = "not_checked";
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "not_established",
      phase: "render",
    });
    facts.render = "visible";
    expect(classifyVisualRunDiagnostic(facts)).toEqual({
      classification: "surface_observed",
      phase: "complete",
    });
  });
});
