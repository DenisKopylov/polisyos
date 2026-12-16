/* eslint-disable testing-library/no-container, testing-library/no-node-access -- real-page DOM mutation is the parity falsifier */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import type {
  ArtifactMissingConfidenceLedgerRiskSpendPacket,
  AvailableConfidenceLedgerRiskSpendPacket,
} from "@polisyos/runtime-api-client";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { onTestFinished } from "vitest";

import { confidenceLedgerRiskSpendQueryKey, queryKeys } from "@/api/queryKeys";
import { acquisitionGrowthPacketV2Schema } from "@/features/runs/api/acquisitionRouteValidators";
import { packetToVisibleCycleBoard } from "@/features/runs/components/cycleBoardPresentation";
import { LOCALE_STORAGE_KEY, SUPPORTED_LOCALES } from "@/shared/i18n/locale";
import { decodeCycleBoardDom } from "@/test/cycleBoardDomTwin";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { cycleBoardProjectionPacketFixture } from "@/test/fixtures/depthNCycleBoard";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { evaluateConfidenceLedgerRiskSpendTwin } from "../export/confidenceLedgerRiskSpendTwin";
import { CONFIDENCE_LEDGER_LIVE_EVALUATION_BUDGET } from "../domain/confidenceLedgerRiskSpend";
import { withConfidenceLedgerTestVisibilityPlatform } from "@/test/confidenceLedgerVisibilityPlatform";

import CycleBoardPage from "./CycleBoardPage";

const CYCLE_BOARD_ENDPOINT =
  "*/api/v1/exports/governed-projections/depth-n-cycle-board";
const RISK_SPEND_ENDPOINT =
  "*/api/v1/exports/governed-projections/confidence-ledger-risk-spend";
const ACQUISITION_ENDPOINT =
  "*/api/v1/exports/governed-projections/acquisition-growth";
const ACQUISITION_SOURCE_HASH = `sha256:${"a".repeat(64)}`;
const ACQUISITION_DEPENDENCY_HASH = `sha256:${"b".repeat(64)}`;
const ACQUISITION_SEMANTIC_HASH = `sha256:${"c".repeat(64)}`;
const ACQUISITION_PROJECTION_HASH = `sha256:${"d".repeat(64)}`;

const riskSpendReaderFields = [
  ["population_state", "Register status", "Стан реєстру"],
  ["population_count", "Certificates issued", "Видані сертифікати"],
  ["authority_posture", "Institutional authority", "Інституційний орган"],
  [
    "appointment_denominator_state",
    "Verified appointment check",
    "Перевірка підтверджених призначень",
  ],
  [
    "appointment_sufficiency_state",
    "Sufficiency of verified appointments",
    "Достатність підтверджених призначень",
  ],
  ["promotion_blockers", "Barriers to promotion", "Перешкоди для промоції"],
  [
    "register_blockers",
    "Barriers to issuing certificates",
    "Перешкоди для видачі сертифікатів",
  ],
  [
    "would_populate_when",
    "Conditions for issuing certificates",
    "Умови видачі сертифікатів",
  ],
  [
    "verified_appointment_refs",
    "Verified appointments",
    "Підтверджені призначення",
  ],
  ["source.validation.status", "Source validation", "Перевірка джерела"],
] as const;

const riskSpendReaderStates = [
  ["population_state", "Confirmed empty", "Підтверджено, що реєстр порожній"],
  [
    "authority_posture",
    "Institutional authority has not been appointed",
    "Інституційний орган не призначено",
  ],
  [
    "appointment_denominator_state",
    "No verified appointments were found",
    "Підтверджених призначень не знайдено",
  ],
  [
    "appointment_sufficiency_state",
    "Sufficiency of appointments has not been established",
    "Достатність призначень не встановлено",
  ],
  [
    "source.validation.status",
    "Source passed owner validation",
    "Джерело пройшло перевірку власника",
  ],
] as const;

function acquisitionGrowthPacketFixture() {
  return acquisitionGrowthPacketV2Schema.parse({
    absence_reason: null,
    as_of: "2026-08-27T12:00:00Z",
    authoritative_for: ["acquisition_gap_shape"],
    availability: "available",
    export_replay_contract: "policyos.runtime.export_replay_binding.v1",
    freshness: {
      basis: "request_observation",
      observed_at: "2026-08-27T12:00:00Z",
      source_as_of: null,
      state: "observed",
    },
    intended_audience: "REVIEWER",
    may_not_use_for: ["current_acquisition_authority"],
    packet_schema_version: "policyos.runtime.governed_projection_packet.v1",
    payload: {
      backlog: [],
      carrier_liveness: {
        carrier_disposition: "carrier_current_source_profile_mismatch",
        connector_id: "worldbank.wdi",
        execution_tier: "transport_ready",
        tier_decay_findings: ["execution_tier_decay:transport_ready"],
      },
      n13b_history: {
        admission: "not_reached",
        attempt_count: 5,
        epoch_qualification: {
          appointment_state: "unappointed",
          appointment_would_establish:
            "authority to qualify native semantic production, append its history head and permit overlay activation",
          appointment_would_not_establish: [
            "gap shape",
            "passport validity",
            "positive delta",
            "re-entry",
          ],
          authority_owner_ref: null,
          authority_role: "semantic epoch policy-admission qualifier",
          code: "policy_admission_missing",
          epoch_state: "pending_epoch_activation",
          status: "not_established",
        },
        execution_phase: "terminal",
        overlay_epoch_count: 0,
        quarantine: "raw_terminal",
        quarantine_count: 2,
        raw_response_count: 2,
        reentry: "deeper_terminal",
        response_admitted_count: 0,
        terminal_count: 5,
        world_growth: "no_growth",
      },
      schema_version: "policyos.runtime.acquisition_growth_projection.v2",
      structural_routes: [],
      summary: {
        actual_network_call_count: 18,
        backlog_count: 0,
        family_scorecard_count: 12,
        metric_resolution_count: 124,
        selected_record_count: 144,
        structural_route_count: 0,
      },
    },
    projection_hash: ACQUISITION_PROJECTION_HASH,
    projection_id: "acquisition-growth",
    projection_rule_version: "policyos.runtime.governed_projection.v1",
    replay_address: "/api/v1/exports/governed-projections/acquisition-growth",
    source: {
      artifact_content_hash: ACQUISITION_SOURCE_HASH,
      declared_content_hash: null,
      related_artifact_bindings: [],
      relative_path: "acquisition-growth:N13a+N13b",
      validation: {
        bound_artifact_content_hash: ACQUISITION_SOURCE_HASH,
        bound_dependency_aggregate_identity: ACQUISITION_DEPENDENCY_HASH,
        bound_dependency_count: 6,
        issue_codes: [],
        semantic_projection_hash: ACQUISITION_SEMANTIC_HASH,
        semantic_projection_hash_rule_version: "v1",
        status: "passed",
        validator_id:
          "polisyos.runtime.http.services.governed_projection_validation_worker:validate_acquisition_growth",
        validator_version: "policyos.runtime.acquisition_growth_projection.v2",
      },
    },
    source_dependency_hash: ACQUISITION_DEPENDENCY_HASH,
    source_rule_version: "GY-plan-rev18+3.5.12-D1-D6",
    source_schema_version: "policyos.runtime.acquisition_growth_projection.v2",
    stable_address: "/api/v1/exports/governed-projections/acquisition-growth",
  });
}

const NativeRequest = globalThis.Request;

class AbsoluteTestRequest extends NativeRequest {
  constructor(input: RequestInfo | URL, init?: RequestInit) {
    super(
      typeof input === "string"
        ? new URL(input, "http://localhost").toString()
        : input,
      init,
    );
  }
}

function required(container: HTMLElement, selector: string): HTMLElement {
  // The mutation falsifier intentionally edits the rendered DOM after mount.
  const element = container.querySelector(selector);
  if (!(element instanceof HTMLElement)) {
    throw new Error(`Missing Cycle Board test region: ${selector}`);
  }
  return element;
}

async function openRiskSpendDialog(root: HTMLElement): Promise<void> {
  const trigger = required(root, "figure button");
  const user = userEvent.setup();
  await user.click(trigger);
}

function readBlobBytes(blob: Blob): Promise<Uint8Array> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("Failed to read Cycle Board export"));
    reader.onload = () => {
      if (!(reader.result instanceof ArrayBuffer)) {
        reject(new TypeError("Cycle Board export was not an ArrayBuffer"));
        return;
      }
      resolve(new Uint8Array(reader.result));
    };
    reader.readAsArrayBuffer(blob);
  });
}

function availableRiskPacket(): AvailableConfidenceLedgerRiskSpendPacket {
  const openApi = JSON.parse(
    readFileSync(
      resolve(process.cwd(), "../../schemas/runtime_api_v1.openapi.json"),
      "utf8",
    ),
  ) as {
    paths: Record<
      string,
      {
        get: {
          responses: Record<
            string,
            {
              content: Record<
                string,
                {
                  examples: {
                    default: {
                      value: AvailableConfidenceLedgerRiskSpendPacket;
                    };
                  };
                }
              >;
            }
          >;
        };
      }
    >;
  };
  return structuredClone(
    openApi.paths[
      "/api/v1/exports/governed-projections/confidence-ledger-risk-spend"
    ].get.responses["200"].content["application/json"].examples.default.value,
  );
}

function installPacketResponse() {
  const packet = cycleBoardProjectionPacketFixture();
  const acquisitionPacket = acquisitionGrowthPacketFixture();
  const wireText = `\n${JSON.stringify(packet, null, 2)}\n`;
  const wireBytes = new TextEncoder().encode(wireText);
  const riskPacket = availableRiskPacket();
  const riskWireText = `\n${JSON.stringify(riskPacket, null, 2)}\n`;
  const riskWireBytes = new TextEncoder().encode(riskWireText);
  let authRequests = 0;
  let acquisitionRequests = 0;
  const acquisitionPayloadSchemaVersions: string[] = [];
  let requests = 0;
  let riskRequests = 0;
  server.use(
    http.get("*/api/v1/auth/me", () => {
      authRequests += 1;
      return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
    }),
    http.get(CYCLE_BOARD_ENDPOINT, () => {
      requests += 1;
      return new HttpResponse(wireText, {
        headers: { "content-type": "application/json" },
        status: 200,
      });
    }),
    http.get(RISK_SPEND_ENDPOINT, () => {
      riskRequests += 1;
      return new HttpResponse(riskWireText, {
        headers: { "content-type": "application/json" },
        status: 200,
      });
    }),
    http.get(ACQUISITION_ENDPOINT, ({ request }) => {
      acquisitionRequests += 1;
      acquisitionPayloadSchemaVersions.push(
        new URL(request.url).searchParams.get("payload_schema_version") ?? "",
      );
      return HttpResponse.json(acquisitionPacket);
    }),
  );
  return {
    acquisitionPacket,
    acquisitionPayloadSchemaVersions: () => [
      ...acquisitionPayloadSchemaVersions,
    ],
    acquisitionRequests: () => acquisitionRequests,
    authRequests: () => authRequests,
    packet,
    requests: () => requests,
    riskPacket,
    riskRequests: () => riskRequests,
    riskWireBytes,
    riskWireText,
    wireBytes,
    wireText,
  };
}

async function renderRealBoard() {
  const response = installPacketResponse();
  const view = renderWithProviders(<CycleBoardPage />, {
    initialEntries: ["/runs/cycle-board"],
  });
  try {
    await screen.findByTestId("cycle-board", {}, { timeout: 5_000 });
    await waitFor(
      () => {
        // This is the production-twin root, not a test-only identifier.
        expect(
          view.container.querySelector(
            '[data-confidence-surface="risk-spend"]',
          ),
        ).not.toBeNull();
      },
      { timeout: 5_000 },
    );
  } catch (error) {
    const authState = view.queryClient.getQueryState(queryKeys.authMe());
    throw new Error(
      `Cycle Board did not mount; auth requests=${String(response.authRequests())}; board requests=${String(response.requests())}; risk requests=${String(response.riskRequests())}; auth error=${String(authState?.error)}; auth state=${JSON.stringify(authState)}`,
      { cause: error },
    );
  }
  return { ...response, ...view };
}

function expectDomMismatch(
  container: HTMLElement,
  expected: ReturnType<typeof packetToVisibleCycleBoard>,
) {
  let decoded: ReturnType<typeof decodeCycleBoardDom> | undefined;
  let failure: unknown;
  try {
    decoded = decodeCycleBoardDom(container);
  } catch (error) {
    failure = error;
  }
  if (failure === undefined) {
    expect(decoded).not.toEqual(expected);
  }
}

describe("CycleBoardPage MACHINE/rendered-DOM parity", () => {
  beforeEach(() => {
    vi.stubGlobal("Request", AbsoluteTestRequest);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("decodes the complete real page DOM to the packet presentation", async () => {
    const {
      acquisitionPacket,
      acquisitionPayloadSchemaVersions,
      acquisitionRequests,
      authRequests,
      container,
      packet,
      queryClient,
      requests,
    } = await renderRealBoard();

    expect(authRequests()).toBe(1);
    expect(queryClient.getQueryData(queryKeys.authMe())).toMatchObject({
      user_id: TEST_AUTH_ME_RESPONSE.user_id,
      tenant_id: TEST_AUTH_ME_RESPONSE.tenant_id,
      cell_id: TEST_AUTH_ME_RESPONSE.cell_id,
      roles: expect.arrayContaining(["analyst"]),
      permissions: expect.arrayContaining(["runs.review"]),
    });
    expect(decodeCycleBoardDom(container)).toEqual(
      packetToVisibleCycleBoard(packet),
    );
    expect(requests()).toBe(1);
    await screen.findByTestId("acquisition-growth-surface");
    expect(acquisitionRequests()).toBe(1);
    expect(acquisitionPayloadSchemaVersions()).toEqual(["v2"]);
    expect(
      JSON.parse(
        screen.getByTestId("acquisition-growth-surface").dataset
          .acquisitionRaw ?? "null",
      ),
    ).toEqual(acquisitionPacket);
    expect(screen.queryAllByTestId("cycle-board-movement")).toHaveLength(0);
  });

  it("admits the real response and independently evaluates the visible risk-spend DOM", async () => {
    const { container, riskPacket, riskRequests, riskWireBytes } =
      await renderRealBoard();
    const root = required(container, '[data-confidence-surface="risk-spend"]');
    await openRiskSpendDialog(root);

    const result = await withConfidenceLedgerTestVisibilityPlatform(
      root.ownerDocument,
      () =>
        evaluateConfidenceLedgerRiskSpendTwin({
          evaluationMode: "exact_finite_schema",
          packetCandidate: riskPacket,
          rawPacketBytes: riskWireBytes,
          root,
          stepBudget: CONFIDENCE_LEDGER_LIVE_EVALUATION_BUDGET,
        }),
    );

    expect(result.status).toBe("exact");
    expect(riskRequests()).toBe(1);
  });

  it("renders exactly three visible risk-packet temporal labels with explicit epoch nonreceipt", async () => {
    const { riskPacket } = await renderRealBoard();

    const temporalOwners = [
      screen.getByTestId("confidence-ledger-risk-spend-query-time-semantics"),
      screen.getByTestId("confidence-ledger-risk-spend-time-semantics"),
      screen.getByTestId("confidence-ledger-conditional-time-semantics"),
    ];

    expect(temporalOwners).toHaveLength(3);
    for (const temporalOwner of temporalOwners) {
      const label = within(temporalOwner);
      expect(temporalOwner).toBeVisible();
      expect(
        label.getByTestId("time-semantics-payload-as-of"),
      ).toHaveTextContent(riskPacket.as_of);
      expect(
        label.getByTestId("time-semantics-source-as-of"),
      ).toHaveTextContent(riskPacket.freshness.source_as_of ?? "unknown");
      expect(label.getByTestId("time-semantics-observed-at")).toHaveTextContent(
        riskPacket.freshness.observed_at,
      );
      expect(
        label.getByTestId("time-semantics-source-state"),
      ).toHaveTextContent(riskPacket.freshness.state);
      expect(label.getByTestId("time-semantics-epoch")).toHaveTextContent(
        "Epoch not established",
      );
      expect(label.getByTestId("time-semantics-validity")).toHaveTextContent(
        "not established",
      );
      expect(
        label.getByTestId("time-semantics-revalidation"),
      ).toHaveTextContent("not established");
    }
  });

  it("withholds the previous risk-spend packet and export until revalidation settles", async () => {
    const { container, queryClient, riskPacket, riskWireBytes } =
      await renderRealBoard();
    const exportButton = { name: "Download exact MACHINE packet" };
    expect(screen.getByRole("button", exportButton)).toBeEnabled();
    const queryTime = within(
      screen.getByTestId("confidence-ledger-risk-spend-query-time-semantics"),
    );
    expect(
      queryTime.getByTestId("time-semantics-observed-at"),
    ).toHaveTextContent(riskPacket.freshness.observed_at);

    const withdrawnAt = "2026-11-30T16:26:08.303422Z";
    const missing = {
      absence_reason: "governed confidence-ledger source is absent",
      as_of: withdrawnAt,
      authoritative_for: riskPacket.authoritative_for,
      availability: "artifact_missing",
      export_replay_contract: riskPacket.export_replay_contract,
      freshness: {
        basis: "request_observation",
        observed_at: withdrawnAt,
        source_as_of: null,
        state: "artifact_missing",
      },
      intended_audience: riskPacket.intended_audience,
      intended_audiences: riskPacket.intended_audiences,
      may_not_use_for: riskPacket.may_not_use_for,
      packet_schema_version: riskPacket.packet_schema_version,
      projection_hash: null,
      projection_id: riskPacket.projection_id,
      projection_rule_version: riskPacket.projection_rule_version,
      replay_address: null,
      replay_pins: null,
      source_artifact_content_hash: null,
      source_blocked_reason: null,
      source_dependency_hash: null,
      source_rule_version: null,
      source_schema_version: null,
      stable_address: riskPacket.stable_address,
      worker_validation_receipt_hash: null,
      worker_validation_receipt_ref: null,
    } satisfies ArtifactMissingConfidenceLedgerRiskSpendPacket;
    let finishRead!: () => void;
    const currentRead = new Promise<void>((resolve) => {
      finishRead = resolve;
    });
    const requestStarted = vi.fn();
    server.use(
      http.get(RISK_SPEND_ENDPOINT, async () => {
        requestStarted();
        await currentRead;
        return HttpResponse.json(missing);
      }),
    );
    const selection = {
      exact: true,
      queryKey: confidenceLedgerRiskSpendQueryKey(),
    };
    const revalidation = queryClient.refetchQueries(selection);
    try {
      await waitFor(() => expect(requestStarted).toHaveBeenCalledTimes(1));
      await waitFor(() => {
        expect(
          screen.queryByRole("button", exportButton),
        ).not.toBeInTheDocument();
        expect(
          container.querySelector('[data-confidence-surface="risk-spend"]'),
        ).toBeNull();
        expect(
          queryTime.getByTestId("time-semantics-observed-at"),
        ).not.toHaveTextContent(riskPacket.freshness.observed_at);
      });
      expect(screen.getByTestId("cycle-board")).toBeVisible();
    } finally {
      finishRead();
      await act(() => revalidation);
    }

    expect(await screen.findByText(missing.absence_reason)).toBeVisible();
    expect(
      queryTime.getByTestId("time-semantics-observed-at"),
    ).toHaveTextContent(withdrawnAt);
    expect(screen.queryByRole("button", exportButton)).not.toBeInTheDocument();

    const replacementText = JSON.stringify(riskPacket);
    const replacementBytes = new TextEncoder().encode(replacementText);
    const createObjectUrl = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:ds17-current");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );
    server.use(
      http.get(
        RISK_SPEND_ENDPOINT,
        () =>
          new HttpResponse(replacementText, {
            headers: { "content-type": "application/json" },
          }),
      ),
    );
    await act(() => queryClient.refetchQueries(selection));
    await userEvent
      .setup()
      .click(await screen.findByRole("button", exportButton));
    expect(createObjectUrl).toHaveBeenCalledTimes(1);
    const blob = createObjectUrl.mock.calls[0]?.[0];
    expect(blob).toBeInstanceOf(Blob);
    const exported = await readBlobBytes(blob as Blob);
    expect(exported.byteLength).toBe(replacementBytes.byteLength);
    expect(
      exported.every((byte, index) => byte === replacementBytes[index]),
    ).toBe(true);
    expect(exported.byteLength).not.toBe(riskWireBytes.byteLength);
  });

  it("blocks when list normalization is removed while the page marker remains", async () => {
    const { container, riskPacket, riskWireBytes } = await renderRealBoard();
    const pageRoot = required(container, "[data-ds17-confidence-ledger-page]");
    const normalization = required(pageRoot, ":scope > style");
    const root = required(container, '[data-confidence-surface="risk-spend"]');
    await openRiskSpendDialog(root);

    normalization.textContent =
      "[data-ds17-confidence-ledger-page] :is(button, input, select, textarea) { appearance: none !important; }";
    expect(pageRoot.hasAttribute("data-ds17-confidence-ledger-page")).toBe(
      true,
    );

    await expect(
      withConfidenceLedgerTestVisibilityPlatform(root.ownerDocument, () =>
        evaluateConfidenceLedgerRiskSpendTwin({
          evaluationMode: "exact_finite_schema",
          packetCandidate: riskPacket,
          rawPacketBytes: riskWireBytes,
          root,
          stepBudget: CONFIDENCE_LEDGER_LIVE_EVALUATION_BUDGET,
        }),
      ),
    ).resolves.toEqual({
      reason: "unproved_approximation",
      status: "blocked",
    });
  });

  it.each([
    {
      apply: (root: HTMLElement) => {
        required(
          root,
          '[data-confidence-text="detail.state.appointment_sufficiency_state"]',
        ).textContent = "Appointments are sufficient";
      },
      name: "localized appointment explanation with raw leaf and bytes intact",
      reason: "model_observation_inconsistent",
    },
    {
      apply: (root: HTMLElement) => {
        required(
          root,
          '[data-confidence-leaf="posture.packet_may_not_use_for.0"]',
        ).remove();
        root.dataset.callerDeclaredSafe = "true";
        root.dataset.serverSafeMarker = "verified";
      },
      name: "protected denial while caller and server-safe markers remain",
      reason: "model_observation_inconsistent",
    },
    {
      apply: (root: HTMLElement) => {
        const payload = document.createElement("script");
        payload.hidden = true;
        payload.type = "application/json";
        payload.textContent = JSON.stringify({ authority: "safe" });
        root.append(payload);
      },
      name: "hidden raw payload",
      reason: "parser_or_schema_failure",
    },
    {
      apply: (root: HTMLElement) => {
        root.dataset.testid = "confidence-ledger-parity-proved";
      },
      name: "test-only proof marker",
      reason: "parser_or_schema_failure",
    },
  ])("blocks a $name mutation", async ({ apply, reason }) => {
    const { container, riskPacket, riskWireBytes } = await renderRealBoard();
    const root = required(container, '[data-confidence-surface="risk-spend"]');
    await openRiskSpendDialog(root);

    apply(root);

    await expect(
      withConfidenceLedgerTestVisibilityPlatform(root.ownerDocument, () =>
        evaluateConfidenceLedgerRiskSpendTwin({
          evaluationMode: "exact_finite_schema",
          packetCandidate: riskPacket,
          rawPacketBytes: riskWireBytes,
          root,
          stepBudget: CONFIDENCE_LEDGER_LIVE_EVALUATION_BUDGET,
        }),
      ),
    ).resolves.toEqual({ reason, status: "blocked" });
  });

  it.each([
    {
      apply: (container: HTMLElement) => {
        required(container, "[data-cycle-board-row]").remove();
      },
      name: "dropped row",
    },
    {
      apply: (container: HTMLElement) => {
        const row = required(container, "[data-cycle-board-row]");
        row.parentElement?.append(row.cloneNode(true));
      },
      name: "duplicate row",
    },
    {
      apply: (container: HTMLElement) => {
        required(
          container,
          '[data-cycle-board-field="lifecycleTerminality"]',
        ).setAttribute(
          "data-cycle-board-raw",
          JSON.stringify({
            availability: "available",
            source_ref: "fabricated://default",
            value: false,
          }),
        );
      },
      name: "defaulted lifecycle absence",
    },
    {
      apply: (container: HTMLElement) => {
        required(container, "[data-cycle-board-source]").remove();
      },
      name: "omitted source",
    },
    {
      apply: (container: HTMLElement) => {
        const movement = document.createElement("div");
        movement.setAttribute("data-cycle-board-movement", "");
        movement.setAttribute(
          "data-cycle-board-raw",
          JSON.stringify({ invented: true }),
        );
        required(container, "[data-cycle-board-row]").append(movement);
      },
      name: "fabricated movement",
    },
    {
      apply: (container: HTMLElement) => {
        required(container, "[data-cycle-board-source]").setAttribute(
          "data-cycle-board-raw",
          JSON.stringify("Недоступно"),
        );
      },
      name: "localized raw fact",
    },
  ])("rejects a rendered $name mutation", async ({ apply }) => {
    const { container, packet } = await renderRealBoard();
    const expected = packetToVisibleCycleBoard(packet);
    expect(decodeCycleBoardDom(container)).toEqual(expected);

    apply(container);

    expectDomMismatch(container, expected);
  });

  it("downloads the exact bytes from the one request that rendered the page", async () => {
    const user = userEvent.setup();
    const createObjectUrl = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:cycle-board");
    const revokeObjectUrl = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    // An absent health report cannot change the bytes of the overview.
    server.use(
      http.get(
        "*/api/v1/exports/governed-projections/cycle-board-health",
        () => new HttpResponse(null, { status: 503 }),
      ),
    );
    const { requests, wireBytes, wireText } = await renderRealBoard();
    expect(wireText).not.toBe(
      JSON.stringify(cycleBoardProjectionPacketFixture()),
    );
    expect(requests()).toBe(1);

    await user.click(
      screen.getByRole("button", {
        name: "Download policy design overview data",
      }),
    );

    expect(requests()).toBe(1);
    expect(click).toHaveBeenCalledTimes(1);
    const blob = createObjectUrl.mock.calls[0]?.[0];
    expect(blob).toBeInstanceOf(Blob);
    const downloadedBytes = await readBlobBytes(blob as Blob);
    expect(downloadedBytes.byteLength).toBe(wireBytes.byteLength);
    expect(
      downloadedBytes.every((value, index) => value === wireBytes[index]),
    ).toBe(true);
    expect(revokeObjectUrl).toHaveBeenCalledWith("blob:cycle-board");
  });

  it.each(SUPPORTED_LOCALES)(
    "renders localized risk-spend meanings in %s and downloads identical bytes",
    async (locale) => {
      const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      const previousLanguage = document.documentElement.lang;
      onTestFinished(() => {
        if (previousLocale === null) {
          window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        } else {
          window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
        }
        document.documentElement.lang = previousLanguage;
      });
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const user = userEvent.setup();
      const createObjectUrl = vi
        .spyOn(URL, "createObjectURL")
        .mockReturnValue("blob:confidence-ledger-risk-spend");
      const revokeObjectUrl = vi
        .spyOn(URL, "revokeObjectURL")
        .mockImplementation(() => undefined);
      const click = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => undefined);
      const {
        container,
        riskPacket,
        riskRequests,
        riskWireBytes,
        riskWireText,
      } = await renderRealBoard();
      expect(riskWireText).not.toBe(JSON.stringify(availableRiskPacket()));
      expect(riskRequests()).toBe(1);
      const riskSpend = required(
        container,
        '[data-confidence-surface="risk-spend"]',
      );
      expect(riskSpend).toHaveAttribute("data-confidence-locale", locale);

      for (const [key, en, uk] of riskSpendReaderFields) {
        const term = required(
          riskSpend,
          `dt[data-confidence-text="detail.label.${key}"]`,
        );
        expect(term).toBeVisible();
        expect(term.textContent).toBe(locale === "en" ? en : uk);
        const diagnostic = required(
          riskSpend,
          `dd code[data-confidence-text="detail.raw_key.${key}"]`,
        );
        expect(diagnostic).toBeVisible();
        expect(diagnostic.textContent).toBe(key);
      }
      for (const [key, en, uk] of riskSpendReaderStates) {
        const state = required(
          riskSpend,
          `dd [data-confidence-text="detail.state.${key}"]`,
        );
        expect(state).toBeVisible();
        expect(state.textContent).toBe(locale === "en" ? en : uk);
      }
      expect(
        required(
          riskSpend,
          '[data-confidence-leaf="positive.population_count"]',
        ).textContent,
      ).toBe("0");

      await openRiskSpendDialog(riskSpend);
      await expect(
        withConfidenceLedgerTestVisibilityPlatform(
          riskSpend.ownerDocument,
          () =>
            evaluateConfidenceLedgerRiskSpendTwin({
              evaluationMode: "exact_finite_schema",
              packetCandidate: riskPacket,
              rawPacketBytes: riskWireBytes,
              root: riskSpend,
              stepBudget: CONFIDENCE_LEDGER_LIVE_EVALUATION_BUDGET,
            }),
        ),
      ).resolves.toMatchObject({ status: "exact" });
      await user.keyboard("{Escape}");

      await user.click(
        screen.getByRole("button", {
          name:
            locale === "en"
              ? "Download exact MACHINE packet"
              : "Завантажити точний MACHINE packet",
        }),
      );

      expect(riskRequests()).toBe(1);
      expect(click).toHaveBeenCalledTimes(1);
      const blob = createObjectUrl.mock.calls[0]?.[0];
      expect(blob).toBeInstanceOf(Blob);
      const downloadedBytes = await readBlobBytes(blob as Blob);
      expect(downloadedBytes.byteLength).toBe(riskWireBytes.byteLength);
      expect(
        downloadedBytes.every((value, index) => value === riskWireBytes[index]),
      ).toBe(true);
      expect(revokeObjectUrl).toHaveBeenCalledWith(
        "blob:confidence-ledger-risk-spend",
      );
    },
  );

  it("does not display or export a zero for a missing population count", async () => {
    installPacketResponse();
    const packet = availableRiskPacket();
    const positiveRegister: Partial<typeof packet.payload.positive_register> = {
      ...packet.payload.positive_register,
    };
    delete positiveRegister.population_count;
    server.use(
      http.get(RISK_SPEND_ENDPOINT, () =>
        HttpResponse.json({
          ...packet,
          payload: { ...packet.payload, positive_register: positiveRegister },
        }),
      ),
    );
    const { container } = renderWithProviders(<CycleBoardPage />, {
      initialEntries: ["/runs/cycle-board"],
    });

    expect(
      await screen.findByRole("heading", {
        name: "Confidence-ledger evaluation not established",
      }),
    ).toBeVisible();
    expect(
      container.querySelector(
        '[data-confidence-leaf="positive.population_count"]',
      ),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Download exact MACHINE packet" }),
    ).not.toBeInTheDocument();
  });

  it("detects mutation of the visible acquisition packet without inventing row movement", async () => {
    const {
      acquisitionPacket,
      acquisitionPayloadSchemaVersions,
      acquisitionRequests,
      authRequests,
      queryClient,
    } = await renderRealBoard();
    const surface = await screen.findByTestId("acquisition-growth-surface");
    expect(authRequests()).toBe(1);
    expect(queryClient.getQueryData(queryKeys.authMe())).toMatchObject({
      user_id: TEST_AUTH_ME_RESPONSE.user_id,
      tenant_id: TEST_AUTH_ME_RESPONSE.tenant_id,
      cell_id: TEST_AUTH_ME_RESPONSE.cell_id,
      roles: expect.arrayContaining(["analyst"]),
      permissions: expect.arrayContaining(["runs.review"]),
    });
    expect(acquisitionRequests()).toBe(1);
    expect(acquisitionPayloadSchemaVersions()).toEqual(["v2"]);
    expect(JSON.parse(surface.dataset.acquisitionRaw ?? "null")).toEqual(
      acquisitionPacket,
    );

    surface.setAttribute(
      "data-acquisition-raw",
      JSON.stringify({
        ...acquisitionPacket,
        projection_hash: "sha256:mutated",
      }),
    );

    expect(JSON.parse(surface.dataset.acquisitionRaw ?? "null")).not.toEqual(
      acquisitionPacket,
    );
    expect(screen.queryAllByTestId("cycle-board-movement")).toHaveLength(0);
  });
});
