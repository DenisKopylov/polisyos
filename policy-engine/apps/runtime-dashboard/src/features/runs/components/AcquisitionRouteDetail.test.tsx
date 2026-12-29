import { render, screen, within } from "@testing-library/react";
import type { StructuralRouteProjection } from "@polisyos/runtime-api-client";

import type {
  AdmittedDeltaAcquisitionRouteV11,
  NoGrowthAcquisitionRouteV11,
  PaidInputAdmissionAcquisitionRouteV12,
  PendingAcquisitionRouteV11,
} from "@/features/runs/api/acquisitionRouteValidators";
import { narrowAcquisitionRouteDetail } from "@/features/runs/api/useAcquisitionRoutes";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { Button } from "@polisyos/atlas-ui";

import { AcquisitionRouteDetail } from "./AcquisitionRouteDetail";

const digest = (suffix: string) => `sha256:${suffix.repeat(64).slice(0, 64)}`;

function runRoute(): PendingAcquisitionRouteV11 {
  return {
    authority_badge: "behavioral_fixture_not_production",
    authority_capability: "ready",
    cell_id: "cell-1",
    cost_basis: {
      currency: "USD",
      total_amount: 1250,
    },
    execution_capability: "ready",
    external_nonclosures: [
      "fresh_positive_production_route:absent/unallocated",
    ],
    planner_record_id: "acquisition-plan-1",
    planner_report_hash: "sha256:planner",
    qualification_predicate: "not_established",
    qualification_reason: "policy_admission_missing",
    qualification_status: "pending_epoch_activation",
    recommended_strategy: "targeted_primary_data_collection",
    replay_pins: {
      compiled_content_hash: "sha256:compiled-content",
      compiled_ref: "sha256:compiled",
      cost_basis_hash: "sha256:cost",
      design_problem_ref: "sha256:design-problem",
      source_job_id: "source-job-1",
      terminal_event_id: "terminal-event-1",
    },
    route_id: "sha256:route",
    route_projection_hash: "sha256:route",
    route_status: "costed_actionable",
    run_id: "run-1",
    schema_version: "AcquisitionRouteProjection@1.1",
    tenant_id: "tenant-1",
    world_growth: "not_established",
    admitted_observation_delta: null,
  };
}

function noGrowthRoute(): NoGrowthAcquisitionRouteV11 {
  return {
    ...runRoute(),
    admitted_observation_delta: 0,
    authority_badge: "native_owner_verified",
    qualification_predicate: "independently_reconciled",
    qualification_reason: "native_owner_readback",
    qualification_status: "activated",
    world_growth: "no_growth",
  };
}

function admittedDeltaRoute(): AdmittedDeltaAcquisitionRouteV11 {
  return {
    ...runRoute(),
    admitted_observation_delta: 1,
    authority_badge: "native_owner_verified",
    qualification_predicate: "independently_reconciled",
    qualification_reason: "native_owner_readback",
    qualification_status: "activated",
    world_growth: "admitted_delta",
  };
}

const selectedRef = (suffix: string, kind: string) => ({
  artifact_id: digest(suffix),
  kind,
  media_type: "application/json",
  manifest_profile_sha256: digest("f"),
});

function measurementBasis() {
  return {
    schema_version: "1.0",
    authority: "recommendation_only",
    report_ref: selectedRef("a", "scientist.voi_run_report"),
    supplier_ref: selectedRef("b", "catalog.acquisition_supplier_declaration"),
    objective_id: "service_loss",
    canonical_variable_id: "global.gdp",
    canonical_unit: "usd",
    population: "national_economy",
    country_code: "USA",
    year: 2024,
    request_deadline: "2026-12-08T13:01:05Z",
    options_before: ["continue_current_policy"],
    connector_cost_basis_usd: "125.0",
    connector_cap_usd: "125",
    loss_unit: "normalized service loss",
    measurement_cost_ceiling: 16,
  };
}

function measurementOutcome() {
  return {
    ...measurementBasis(),
    activation_ref: selectedRef(
      "c",
      "epoch.activated_overlay_admission_receipt",
    ),
    reentry_ref: selectedRef(
      "d",
      "runtime_quality.acquisition_overlay_reentry_receipt",
    ),
    previous_data_snapshot_ref: selectedRef("e", "fabric.data_snapshot"),
    world_state_ref: selectedRef("f", "foundry.state_snapshot"),
    world_model_record_hash: digest("1"),
    observation_id: "native-observation",
    observation_value: "29298013000000.0",
    signal: "gdp_at_least_29_trillion",
    options_after: ["activate_targeted_option"],
    world_limitations: ["candidate_simulation_input_only"],
  };
}

function currentMeasurementCandidate() {
  return {
    ...measurementBasis(),
    estimand: "annual national employment share",
    denominator: { total_labor_force: 12_000_000 },
    horizon_days: 90,
    required_precision: 0.25,
    measurement_cost_unit: "normalized service loss",
    gross_value: 8,
    net_value: 3,
    changes_current_choice: true,
    no_response_options: ["continue_current_policy"],
    no_response_effect: "continue_with_current_options",
    unestablished_requirements: [
      "source_freshness",
      "source_version",
      "acquisition_permission",
      "supplier_terms",
      "measurement_method",
      "sample_plan",
      "extraction_quality",
      "privacy_storage_profile",
      "rejected_source_comparison",
      "request_origin_span",
    ],
  };
}

function candidateRouteV13() {
  return {
    ...runRoute(),
    measurement_request: currentMeasurementCandidate(),
    measurement_request_status: "candidate",
    measurement_request_reason: "current_recommendation",
    measurement_action_readiness: "review_required",
    prior_paid_input_admission: null,
    schema_version: "AcquisitionRouteProjection@1.3",
  };
}

function readRoute(packet: Record<string, unknown>) {
  return narrowAcquisitionRouteDetail("run-1", "sha256:route", {
    packet,
    rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
  }).packet;
}

function paidInputAdmissionRoute(): PaidInputAdmissionAcquisitionRouteV12 {
  const ref = (
    suffix: string,
    kind: string,
    mediaType = "application/json",
  ) => ({
    artifact_id: `sha256:${suffix.repeat(64).slice(0, 64)}`,
    kind,
    media_type: mediaType,
    manifest_profile_sha256: `sha256:${suffix.repeat(64).slice(0, 64)}`,
  });
  const selection = {
    schema_version: "NativePaidInputAdmissionSelection@1.0" as const,
    original_action_job_id: "prior-paid-action-1",
    attempt_ref: ref("a", "runtime_quality.acquisition_world_growth_attempt"),
    executing_phase_ref: ref(
      "b",
      "runtime_quality.acquisition_route_phase_receipt",
    ),
    terminal_ref: ref("c", "runtime_quality.acquisition_route_loop_receipt"),
    deferral_ref: ref("d", "runtime_quality.acquisition_world_growth_deferral"),
    negative_receipt_ref: ref(
      "e",
      "epoch.production_receipt",
      "application/vnd.polisyos.epoch-production-receipt+json",
    ),
    prepared_epoch_ref: ref(
      "f",
      "epoch.prepared",
      "application/vnd.polisyos.epoch+json",
    ),
    owner_declared_profile_ref: ref(
      "6",
      "runtime.quality.native_derivation_leaf_cost_profile",
    ),
  };
  const costBasisHash = digest("c");
  return {
    ...runRoute(),
    cost_basis: {
      currency: "USD",
      owner_declared_profile_ref: selection.owner_declared_profile_ref,
      record_content_hash: costBasisHash,
      record_ref: "sha256:historical-cost-basis",
      schema_version: "AcquisitionCostBasisRecord@1.1",
      total_amount: 1250,
    },
    prior_paid_input_admission: selection,
    replay_pins: {
      ...runRoute().replay_pins,
      cost_basis_hash: costBasisHash,
    },
    route_projection_hash: digest("q"),
    route_status: "paid_input_admission_only",
    schema_version: "AcquisitionRouteProjection@1.2",
  };
}

describe("AcquisitionRouteDetail", () => {
  it("keeps a structural owner refusal non-actionable despite forged data hints", () => {
    const ownerProjection = {
      action_eligibility: "not_applicable",
      gap_class: "structural_gap",
      missing_link: "grounding_relation_missing",
      route_class: "not_a_data_gap",
      route_id: "capstone:first_vertical",
      witness_kind: "estimand_binding_refusal",
    } satisfies StructuralRouteProjection;
    const route = {
      ...ownerProjection,
      available_catalog_rows: 99,
      cost: 1,
    };
    render(
      <LocaleProvider>
        <AcquisitionRouteDetail kind="structural" route={route} />
      </LocaleProvider>,
    );

    const detail = screen.getByTestId(
      "acquisition-structural-route-capstone:first_vertical",
    );
    expect(detail).toHaveTextContent("structural_gap");
    expect(detail).toHaveTextContent("not_a_data_gap");
    expect(detail).toHaveTextContent("not_applicable");
    expect(within(detail).queryByRole("button")).not.toBeInTheDocument();
  });

  it("shows a candidate non-data split refusal without enabling acquisition", () => {
    const ownerProjection = {
      action_eligibility: "blocked",
      gap_class: "not_established",
      missing_link: "split_required",
      route_class: "candidate_non_data:legal_mandate,normative_authorization",
      route_id: "candidate:compound-authorization",
      witness_kind: "split_required",
    } satisfies StructuralRouteProjection;
    const route = {
      ...ownerProjection,
      available_catalog_rows: 1_000_000,
      cost: 1,
    };
    render(
      <LocaleProvider>
        <AcquisitionRouteDetail kind="structural" route={route} />
      </LocaleProvider>,
    );

    const detail = screen.getByTestId(
      "acquisition-structural-route-candidate:compound-authorization",
    );
    expect(detail).toHaveTextContent(
      "candidate_non_data:legal_mandate,normative_authorization",
    );
    expect(detail).toHaveTextContent("not_established");
    expect(detail).toHaveTextContent("blocked");
    expect(within(detail).getAllByText("split_required")).toHaveLength(2);
    expect(within(detail).queryByRole("button")).not.toBeInTheDocument();
  });

  it("shows typed requirement, costed plan, strategy, VOI absence and status", () => {
    render(
      <LocaleProvider>
        <AcquisitionRouteDetail
          action={<Button>Review acquisition</Button>}
          kind="run"
          route={runRoute()}
        />
      </LocaleProvider>,
    );

    const detail = screen.getByTestId("acquisition-route-detail");
    expect(detail).toHaveTextContent("sha256:design-problem");
    expect(detail).toHaveTextContent("1250");
    expect(detail).toHaveTextContent("targeted_primary_data_collection");
    expect(detail).toHaveTextContent("Update not established");
    expect(detail).toHaveTextContent("costed_actionable");
    expect(
      within(detail).getByRole("button", { name: "Review acquisition" }),
    ).toBeInTheDocument();
  });

  it("shows the exact prior paid input as admission-only with historical cost context", () => {
    render(
      <LocaleProvider>
        <AcquisitionRouteDetail
          action={<Button>Request current admission review</Button>}
          kind="run"
          route={paidInputAdmissionRoute()}
        />
      </LocaleProvider>,
    );

    const detail = screen.getByTestId("acquisition-route-detail");
    const admission = screen.getByTestId("prior-paid-input-admission");
    expect(admission).toHaveTextContent("prior-paid-action-1");
    expect(admission).toHaveTextContent("sha256:" + "a".repeat(64));
    expect(admission).toHaveTextContent("sha256:" + "c".repeat(64));
    expect(admission).toHaveTextContent("admission only");
    expect(admission).toHaveTextContent(
      "does not grant authority to act or publish",
    );
    expect(admission).toHaveTextContent("simulation result (N5) exists");
    expect(admission).toHaveTextContent("or publish");
    expect(detail).toHaveTextContent("Historical cost basis");
    expect(detail).toHaveTextContent(
      "Historical estimate · not a current offer",
    );
    expect(detail).toHaveTextContent("USD 1250");
    expect(detail).not.toHaveTextContent("USD 0");
    expect(
      within(detail).getByRole("button", {
        name: "Request current admission review",
      }),
    ).toBeInTheDocument();
  });

  it.each([
    {
      expectedLabel: "Update not established",
      route: runRoute(),
      rawOutcome: "not_established",
    },
    {
      expectedLabel: "No membership added to the selected active epoch",
      route: noGrowthRoute(),
      rawOutcome: "no_growth",
    },
    {
      expectedLabel: "Membership added to the selected active epoch",
      route: admittedDeltaRoute(),
      rawOutcome: "admitted_delta",
    },
  ])(
    "shows operator meaning for the selected world-growth outcome: $rawOutcome",
    ({ expectedLabel, rawOutcome, route }) => {
      render(
        <LocaleProvider>
          <AcquisitionRouteDetail kind="run" route={route} />
        </LocaleProvider>,
      );

      const status = screen.getByTestId("acquisition-route-world-growth");
      expect(status).toHaveTextContent(expectedLabel);
      expect(status).not.toHaveTextContent(rawOutcome);
    },
  );

  it("hides the action when either production capability is missing", () => {
    render(
      <LocaleProvider>
        <AcquisitionRouteDetail
          action={<Button>Review acquisition</Button>}
          kind="run"
          route={{ ...runRoute(), execution_capability: "producer_missing" }}
        />
      </LocaleProvider>,
    );

    expect(
      screen.queryByRole("button", { name: "Review acquisition" }),
    ).not.toBeInTheDocument();
  });

  it("shows a verified choice change with separate monetary and loss units", () => {
    const route = readRoute({
      ...admittedDeltaRoute(),
      authority_capability: "producer_missing",
      measurement_request: measurementBasis(),
      measurement_decision: measurementOutcome(),
    });

    render(
      <LocaleProvider>
        <AcquisitionRouteDetail
          action={<Button>Review acquisition</Button>}
          kind="run"
          route={route}
        />
      </LocaleProvider>,
    );

    const result = within(
      screen.getByRole("region", { name: "Measurement recommendation" }),
    );
    expect(result.getByText("continue_current_policy")).toBeVisible();
    expect(result.getByText("activate_targeted_option")).toBeVisible();
    expect(result.getByText("USD 125.0")).toBeVisible();
    expect(result.getByText("16 normalized service loss")).toBeVisible();
    expect(
      result.getByText("29298013000000.0 usd · gdp_at_least_29_trillion"),
    ).toBeVisible();
    expect(result.getByText("national_economy · USA · 2024")).toBeVisible();
    expect(result.getByText("2026-12-08T13:01:05Z")).toHaveAttribute(
      "datetime",
      "2026-12-08T13:01:05Z",
    );
    expect(result.getByText("Recommendation only")).toBeVisible();
    expect(result.getByText("candidate_simulation_input_only")).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Review acquisition" }),
    ).toBeNull();
  });

  it("retains the current option and lawful review when a decision is held", () => {
    const route = readRoute({
      ...runRoute(),
      measurement_request: measurementBasis(),
      measurement_decision_reason: "awaiting_admitted_observation",
    });

    render(
      <LocaleProvider>
        <AcquisitionRouteDetail
          action={<Button>Review acquisition</Button>}
          kind="run"
          route={route}
        />
      </LocaleProvider>,
    );

    const result = within(
      screen.getByRole("region", { name: "Measurement recommendation" }),
    );
    expect(result.getByRole("status")).toHaveTextContent(
      "Waiting for an admitted observation.",
    );
    expect(result.getByText("continue_current_policy")).toBeVisible();
    expect(result.queryByText("Options after the observation")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Review acquisition" }),
    ).toBeVisible();
  });

  it("shows the exact measurement request basis and its unestablished boundaries", () => {
    const route = readRoute(candidateRouteV13());

    render(
      <LocaleProvider>
        <AcquisitionRouteDetail
          action={<Button>Review acquisition</Button>}
          kind="run"
          route={route}
        />
      </LocaleProvider>,
    );

    const result = within(
      screen.getByRole("region", { name: "Measurement recommendation" }),
    );
    expect(result.getByText("annual national employment share")).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Review acquisition" }),
    ).not.toBeInTheDocument();
    expect(result.getByText("total_labor_force: 12000000")).toBeVisible();
    expect(result.getByText("90 days")).toBeVisible();
    expect(result.getByText("0.25")).toBeVisible();
    expect(result.getByText("8 normalized service loss")).toBeVisible();
    expect(result.getByText("3 normalized service loss")).toBeVisible();
    expect(result.getAllByText("continue_current_policy")).toHaveLength(2);
    expect(
      result.getByText(
        "Permission, terms, source version and freshness are unverified.",
      ),
    ).toBeVisible();
    expect(
      result.getByText(
        "Method, sample plan and extraction quality are unverified.",
      ),
    ).toBeVisible();
    expect(
      result.getByText("Privacy and storage requirements are unverified."),
    ).toBeVisible();
    expect(
      result.getByText(
        "The exact confirmed text span or typed requirement is not established.",
      ),
    ).toBeVisible();
  });

  it.each([
    {
      status: "stale",
      reason: "measurement_deadline_elapsed",
      action: "blocked",
      expected: "The request deadline has passed.",
    },
    {
      status: "blocked",
      reason: "measurement_scope_or_supplier_mismatch",
      action: "blocked",
      expected:
        "The selected source no longer matches the requested variable, denominator, geography or period.",
    },
    {
      status: "review_required",
      reason: "measurement_evidence_unverified",
      action: "review_required",
      expected:
        "The request and source basis could not be verified. Review supporting artifacts before collection.",
    },
  ])(
    "shows the changed request state $status",
    ({ status, reason, action, expected }) => {
      const route = readRoute({
        ...runRoute(),
        measurement_action_readiness: action,
        measurement_request_reason: reason,
        measurement_request_status: status,
        prior_paid_input_admission: null,
        schema_version: "AcquisitionRouteProjection@1.3",
      });

      render(
        <LocaleProvider>
          <AcquisitionRouteDetail
            action={<Button>Review acquisition</Button>}
            kind="run"
            route={route}
          />
        </LocaleProvider>,
      );

      const result = within(
        screen.getByRole("region", { name: "Measurement recommendation" }),
      );
      expect(result.getByRole("status")).toHaveTextContent(expected);
      expect(
        screen.queryByRole("button", { name: "Review acquisition" }),
      ).not.toBeInTheDocument();
      expect(result.queryByText("no_measurement_handoff")).toBeNull();
    },
  );

  it("rejects a successful-looking measurement when a deciding property is missing", () => {
    expect(() =>
      readRoute({
        ...admittedDeltaRoute(),
        measurement_request: measurementBasis(),
        measurement_decision: {
          ...measurementOutcome(),
          activation_ref: undefined,
        },
      }),
    ).toThrow();
    expect(() =>
      readRoute({
        ...runRoute(),
        measurement_request: measurementBasis(),
        measurement_decision: measurementOutcome(),
      }),
    ).toThrow();
    expect(() =>
      readRoute({
        ...admittedDeltaRoute(),
        measurement_request: measurementBasis(),
        measurement_decision: {
          ...measurementOutcome(),
          authority: "implementable",
        },
      }),
    ).toThrow();
    expect(() =>
      readRoute({
        ...admittedDeltaRoute(),
        measurement_request: measurementBasis(),
        measurement_decision: { ...measurementOutcome(), population: "region" },
      }),
    ).toThrow();
  });
});
