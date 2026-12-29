import { onlineManager } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { Route, Routes } from "react-router-dom";

import { HumanDecisionGate } from "@/features/runs/components/HumanDecisionGate";
import CaseWorkspacePage from "@/features/runs/routes/CaseWorkspacePage";
import { buildHumanDecisionFacts } from "@/features/runs/domain/humanDecisionPresentation";
import { humanDecisionGateResponseSchema } from "@/api/validators";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { runPaperPacketFixture } from "@/test/fixtures/runPaper";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/msw/server";
import {
  availableHumanDecisionGate,
  humanDecisionDigest,
  humanDecisionReviewEffectivenessFixture,
  humanDecisionSourceRef,
} from "@/test/fixtures/humanDecision";

const permissions = vi.hoisted(() => ({ canCreateHumanDecision: true }));

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/app/authz/AuthzProvider")>();
  return {
    ...actual,
    useAuthzDecision: () => ({
      can: (permission: string) =>
        permission === "runs.review" ||
        (permission === "runs.human_decisions.create" &&
          permissions.canCreateHumanDecision),
      kind: "verified",
    }),
  };
});

const digest = humanDecisionDigest;
const sourceRef = humanDecisionSourceRef;
const appealHref =
  "/runs/run-1/case?appeal_case_id=case.fixture" +
  `&source_kind=agent_action_authority&source_ref=${encodeURIComponent(sourceRef)}`;
const available = availableHumanDecisionGate();

function renderGate(body: Record<string, unknown>) {
  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json({
        ...TEST_AUTH_ME_RESPONSE,
        auth_session_revision: `sha256:${"1".repeat(64)}`,
      }),
    ),
    http.get("*/api/v1/runs/:runId/design-workspace", () =>
      HttpResponse.json({ code: "workspace_unavailable" }, { status: 404 }),
    ),
    http.get("*/api/v1/runs/:runId/case-inspection", () =>
      HttpResponse.json(runPaperPacketFixture()),
    ),
    http.get("*/api/v1/runs/:runId/acquisition-routes", () =>
      HttpResponse.json({ routes: [], run_id: "run-1" }),
    ),
    http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
      HttpResponse.json(body),
    ),
    http.get("*/api/v1/runs/:runId/human-decisions/review-effectiveness", () =>
      HttpResponse.json(humanDecisionReviewEffectivenessFixture()),
    ),
  );
  return renderWithProviders(
    <Routes>
      <Route path="/runs/:runId/case" element={<CaseWorkspacePage />} />
    </Routes>,
    {
      initialEntries: [
        `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(sourceRef)}&action_kind=data_request`,
      ],
    },
  );
}

function captureHumanDecisionGate(packet: typeof available) {
  const parsed = humanDecisionGateResponseSchema.parse(packet);
  return {
    packet: parsed,
    rawPacketBytes: new TextEncoder().encode(JSON.stringify(parsed)),
  };
}

describe("HumanDecisionGate", () => {
  afterEach(() => {
    permissions.canCreateHumanDecision = true;
    onlineManager.setOnline(true);
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("shows mandate evidence rights and TTL before actions", async () => {
    renderGate(available);
    const gate = await screen.findByTestId("human-decision-gate");
    for (const value of [
      "mandate://fixture",
      "evidence://opened",
      "data_steward",
      "reviewer_console",
      "2026-08-24T12:30:00Z",
    ]) {
      expect(gate).toHaveTextContent(value);
    }
    expect(
      within(gate).getByRole("button", { name: /approve/i }),
    ).toBeEnabled();
    expect(gate).toHaveTextContent(
      "The server revalidates the exact intersection of every signed deadline immediately before action.",
    );

    const semantics = within(
      within(gate).getByTestId("human-decision-gate-time-semantics"),
    );
    expect(
      semantics.getByTestId("time-semantics-epoch-status"),
    ).toHaveTextContent("not established");
    expect(semantics.getByTestId("time-semantics-as-of")).toHaveTextContent(
      "Time not established",
    );
    expect(semantics.getByTestId("time-semantics-as-of")).toHaveAttribute(
      "data-raw-value",
      "epoch_projection_not_established",
    );
    for (const axis of ["valid-at", "tx-at", "source-as-of"]) {
      expect(semantics.getByTestId(`time-semantics-${axis}`)).toHaveTextContent(
        "unknown",
      );
    }
  });

  it("keeps draft fields on an identical signed read and clears them for a sibling basis", () => {
    const original = availableHumanDecisionGate();
    const onSubmit = vi.fn(async () => undefined);
    const onOpenEvidence = vi.fn(async () => undefined);
    const props = {
      canMutate: true,
      onOpenEvidence,
      onSubmit,
    };
    const view = renderWithProviders(
      <HumanDecisionGate
        {...props}
        captured={captureHumanDecisionGate(original)}
      />,
      { initialEntries: ["/runs/run-1/case"] },
    );

    for (const [label, value] of [
      ["Accountability statement", "This explains my decision."],
      [
        "Dissent / disconfirming evidence",
        "I considered this counterevidence.",
      ],
      ["Override reason", "The stated exception applies."],
      ["Blocking reason", "A required condition is unmet."],
      ["Decision mode", "override"],
    ] as const) {
      const field = screen.getByLabelText(label);
      fireEvent.change(field, { target: { value } });
      expect(field).toHaveValue(value);
    }

    const sameRead = captureHumanDecisionGate(structuredClone(original));
    view.rerender(<HumanDecisionGate {...props} captured={sameRead} />);
    expect(screen.getByLabelText("Accountability statement")).toHaveValue(
      "This explains my decision.",
    );
    expect(
      screen.getByLabelText("Dissent / disconfirming evidence"),
    ).toHaveValue("I considered this counterevidence.");
    expect(screen.getByLabelText("Decision mode")).toHaveValue("override");

    const nextSourceRef = digest("9");
    const nextBasisRef = digest("8");
    const nextRequestRef = digest("7");
    const nextExposureSessionRef = digest("6");
    const evidenceDigest = original.exposure.completed_artifact_digests[1]!;
    const selector = {
      ...original.continuation!,
      basis_digest: nextBasisRef,
      basis_ref: nextBasisRef,
      decision_request_digest: nextRequestRef,
      decision_request_ref: nextRequestRef,
      exposure_session_ref: nextExposureSessionRef,
      source_ref: nextSourceRef,
    };
    const sibling = humanDecisionGateResponseSchema.parse({
      ...original,
      continuation: selector,
      contestability: {
        ...original.contestability!,
        href:
          "/runs/run-1/case?appeal_case_id=case.fixture" +
          `&source_kind=agent_action_authority&source_ref=${encodeURIComponent(nextSourceRef)}`,
        source_ref: nextSourceRef,
      },
      decision_request_digest: nextRequestRef,
      decision_request_ref: nextRequestRef,
      exposure: {
        ...original.exposure,
        completed_artifact_digests: [nextBasisRef, evidenceDigest],
        exposure_session_ref: nextExposureSessionRef,
        required_artifact_digests: [nextBasisRef, evidenceDigest],
      },
      source_ref: nextSourceRef,
      submission: {
        ...original.submission!,
        selector,
      },
    });
    view.rerender(
      <HumanDecisionGate
        {...props}
        captured={captureHumanDecisionGate(sibling)}
      />,
    );
    expect(screen.getByLabelText("Accountability statement")).toHaveValue("");
    expect(
      screen.getByLabelText("Dissent / disconfirming evidence"),
    ).toHaveValue("");
    expect(screen.getByLabelText("Override reason")).toHaveValue("");
    expect(screen.getByLabelText("Blocking reason")).toHaveValue("");
    expect(screen.getByLabelText("Decision mode")).toHaveValue("ordinary");
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("renders every parsed packet fact in its DOM roster", async () => {
    renderGate(available);
    await screen.findByTestId("human-decision-gate");
    const rows = screen.getAllByTestId("human-decision-fact");
    const rendered = rows.map((row) => ({
      path: row.dataset.humanDecisionPath,
      value: within(row).getByRole("definition").textContent,
    }));

    expect(rendered).toEqual(
      buildHumanDecisionFacts(humanDecisionGateResponseSchema.parse(available)),
    );
  });

  describe.each([
    {
      locale: "en",
      noDecisionAction:
        "Decision actions are unavailable here. You can review the materials or contact the responsible reviewer.",
      evidenceFailed:
        "Review materials could not be loaded. Try opening them again.",
      actionOutcomeUnconfirmed:
        "There was a problem with this action. Check the run status before trying again.",
      ordinaryMode: "Standard decision",
      decisionModeLabel: "Decision mode",
      overrideMode: "Approval with a reason to override",
      blockingMode: "Rejection with a blocking reason",
      openEvidence: "Open evidence",
      technicalDetails: "Technical details",
    },
    {
      locale: "uk",
      noDecisionAction:
        "Дії з ухвалення рішення тут недоступні. Ви можете ознайомитися з матеріалами або звернутися до відповідального рецензента.",
      evidenceFailed:
        "Не вдалося завантажити матеріали для перевірки. Спробуйте відкрити їх ще раз.",
      actionOutcomeUnconfirmed:
        "Під час виконання цієї дії виникла проблема. Перевірте стан запуску, перш ніж повторювати спробу.",
      ordinaryMode: "Звичайне рішення",
      decisionModeLabel: "Режим рішення",
      overrideMode: "Схвалення з\u00a0поясненням причини перевизначення",
      blockingMode: "Відхилення із зазначенням причини блокування",
      openEvidence: "Відкрити доказ",
      technicalDetails: "Технічні відомості",
    },
  ])(
    "gate action notices ($locale)",
    ({
      locale,
      noDecisionAction,
      evidenceFailed,
      actionOutcomeUnconfirmed,
      ordinaryMode,
      decisionModeLabel,
      overrideMode,
      blockingMode,
      openEvidence,
      technicalDetails,
    }) => {
      beforeEach(() => {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      });

      it("explains the unavailable decision action while preserving the available gate and readback", async () => {
        const user = userEvent.setup();
        permissions.canCreateHumanDecision = false;
        renderGate(available);
        const gate = within(await screen.findByTestId("human-decision-gate"));
        expect(
          gate.getAllByText("available", { exact: true })[0],
        ).toBeVisible();
        expect(
          gate.queryByRole("button", { name: /^(approve|схвалити)$/iu }),
        ).not.toBeInTheDocument();
        expect(
          screen.getByTestId("human-decision-machine-export"),
        ).toBeEnabled();
        expect(gate.getByText(noDecisionAction)).toBeVisible();

        const code = gate.getByText("DS9-HUMAN-DECISION-PERMISSION-REQUIRED");
        expect(code).not.toBeVisible();
        await user.click(
          gate.getByText(technicalDetails, { selector: "summary" }),
        );
        expect(code).toBeVisible();
      });

      it("explains a failed evidence request and leaves the same evidence action available", async () => {
        const user = userEvent.setup();
        const evidenceErrorCode = "fixture_review_materials_unavailable";
        const fetchMaterials = vi.fn();
        server.use(
          http.get(
            "*/api/v1/runs/:runId/human-decision-evidence/:digest/content",
            () => {
              fetchMaterials();
              return HttpResponse.json(
                {
                  code: evidenceErrorCode,
                  detail:
                    "The controlled fixture could not return the requested material.",
                  status: 503,
                  title: "Unavailable",
                  type: "about:blank",
                },
                { status: 503 },
              );
            },
          ),
        );
        renderGate(
          availableHumanDecisionGate({
            exposure: {
              ...available.exposure,
              completed_artifact_digests:
                available.exposure.completed_artifact_digests.slice(0, 1),
            },
            reason_codes: ["DS9-EVIDENCE-EXPOSURE-INCOMPLETE"],
            reasons: [
              {
                code: "DS9-EVIDENCE-EXPOSURE-INCOMPLETE",
                message:
                  "The required material must be opened before a decision.",
                status: "blocked",
              },
            ],
            status: "blocked",
            submission: null,
          }),
        );
        const gate = within(await screen.findByTestId("human-decision-gate"));
        const evidence = gate.getByRole("button", { name: openEvidence });
        await user.click(evidence);
        const alert = await gate.findByRole("alert");
        expect(fetchMaterials).toHaveBeenCalledTimes(1);
        expect(alert).toHaveTextContent(evidenceFailed);
        expect(gate.getAllByText("blocked", { exact: true })[0]).toBeVisible();
        expect(evidence).toBeEnabled();

        const code = gate.getByText(evidenceErrorCode);
        expect(code).not.toBeVisible();
        await user.click(
          gate.getByText(technicalDetails, { selector: "summary" }),
        );
        expect(code).toBeVisible();
      });

      it("localizes decision mode labels while retaining wire values", async () => {
        renderGate(available);
        const gate = within(await screen.findByTestId("human-decision-gate"));
        const approveMode = gate.getByRole("combobox", {
          name: decisionModeLabel,
        });
        expect(approveMode).toHaveValue("ordinary");
        expect(approveMode).toHaveDisplayValue(ordinaryMode);
        expect(
          within(approveMode).getByRole("option", { name: overrideMode }),
        ).toHaveValue("override");
        expect(
          gate.getByText(blockingMode, {
            selector: "dd#human-decision-mode-reject",
          }),
        ).toBeVisible();
        expect(
          gate.getByText(ordinaryMode, {
            selector: "dd#human-decision-mode-request_evidence",
          }),
        ).toBeVisible();
      });

      it("shows a localized submission alert and hides its code in technical details", async () => {
        const user = userEvent.setup();
        const submit = vi.fn();
        const recover = vi.fn();
        const submissionErrorCode =
          "fixture_human_decision_recovery_unavailable";
        server.use(
          http.post("*/api/v1/runs/:runId/human-decisions", () => {
            submit();
            return HttpResponse.json(
              {
                code: "fixture_human_decision_submission_unavailable",
                detail:
                  "The controlled fixture could not persist the decision.",
                status: 503,
                title: "Unavailable",
                type: "about:blank",
              },
              { status: 503 },
            );
          }),
          http.post("*/api/v1/runs/:runId/human-decisions/recovery", () => {
            recover();
            return HttpResponse.json(
              {
                code: submissionErrorCode,
                detail: "The controlled fixture could not confirm custody.",
                status: 503,
                title: "Unavailable",
                type: "about:blank",
              },
              { status: 503 },
            );
          }),
        );
        renderGate(available);
        const gate = within(await screen.findByTestId("human-decision-gate"));

        await user.type(
          gate.getByLabelText(
            /accountability statement|заява про підзвітність/iu,
          ),
          "I accept accountability.",
        );
        await user.type(
          gate.getByLabelText(/dissent|незгода/iu),
          "No disconfirming evidence remains.",
        );
        await user.click(
          gate.getByRole("button", { name: /approve|схвалити/iu }),
        );

        const alert = await gate.findByRole("alert");
        expect(submit).toHaveBeenCalledTimes(1);
        expect(recover).toHaveBeenCalledTimes(1);
        expect(alert).toHaveTextContent(actionOutcomeUnconfirmed);
        expect(alert).not.toHaveTextContent(submissionErrorCode);
        const code = gate.getByText(submissionErrorCode);
        expect(code).not.toBeVisible();
        await user.click(
          gate.getByText(technicalDetails, { selector: "summary" }),
        );
        expect(code).toBeVisible();
      });
    },
  );

  it("preserves repeated evidence obligations by occurrence", async () => {
    const repeated = structuredClone(available);
    const evidenceDigest = repeated.exposure.required_artifact_digests[1]!;
    repeated.decision_request!.five_rights_binding.required_information_refs = [
      evidenceDigest,
      evidenceDigest,
    ];
    repeated.exposure.required_artifact_digests.push(evidenceDigest);
    repeated.exposure.completed_artifact_digests =
      repeated.exposure.completed_artifact_digests.slice(0, 2);
    repeated.status = "blocked";
    repeated.reasons = [
      {
        code: "DS9-EVIDENCE-EXPOSURE-INCOMPLETE",
        message: "One repeated evidence delivery remains incomplete.",
        status: "blocked",
      },
    ];
    repeated.reason_codes = ["DS9-EVIDENCE-EXPOSURE-INCOMPLETE"];
    repeated.submission = null;

    renderGate(repeated);
    const evidence = await screen.findByRole("region", {
      name: /evidence exposure/i,
    });
    expect(within(evidence).getAllByText("opened")).toHaveLength(2);
    expect(
      within(evidence).getAllByRole("button", { name: /open evidence/i }),
    ).toHaveLength(1);
  });

  it("surfaces rubber-stamp blocked reason without mutation", async () => {
    let posts = 0;
    server.use(
      http.post("*/api/v1/runs/:runId/human-decisions", () => {
        posts += 1;
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    renderGate({
      ...available,
      status: "blocked",
      reason_codes: [
        "DS9-RUBBER-STAMP",
        "DS9-MANDATE-NOT-SHOWN",
        "DS9-EVIDENCE-NOT-OPENED",
      ],
      reasons: [
        {
          code: "DS9-RUBBER-STAMP",
          message: "Evidence was not opened.",
          status: "blocked",
        },
        {
          code: "DS9-MANDATE-NOT-SHOWN",
          message: "Mandate was not shown.",
          status: "blocked",
        },
        {
          code: "DS9-EVIDENCE-NOT-OPENED",
          message: "Required evidence is unopened.",
          status: "blocked",
        },
      ],
      submission: null,
    });
    const gate = await screen.findByTestId("human-decision-gate");
    for (const code of [
      "DS9-RUBBER-STAMP",
      "DS9-MANDATE-NOT-SHOWN",
      "DS9-EVIDENCE-NOT-OPENED",
    ]) {
      expect(gate).toHaveTextContent(code);
    }
    expect(
      within(gate).queryByRole("button", { name: /approve/i }),
    ).not.toBeInTheDocument();
    expect(posts).toBe(0);
  });

  it("renders wrong-role expired-TTL and cross-authority reasons", async () => {
    renderGate({
      ...available,
      status: "blocked",
      reason_codes: [
        "DS9-WRONG-ROLE",
        "DS9-DECISION-TTL-EXPIRED",
        "DS9-AUTHORITY-CROSS-USE",
      ],
      reasons: [
        { code: "DS9-WRONG-ROLE", message: "Wrong role.", status: "blocked" },
        {
          code: "DS9-DECISION-TTL-EXPIRED",
          message: "TTL expired.",
          status: "blocked",
        },
        {
          code: "DS9-AUTHORITY-CROSS-USE",
          message: "Authority cross-use.",
          status: "blocked",
        },
      ],
      submission: null,
    });
    const gate = await screen.findByTestId("human-decision-gate");
    for (const code of [
      "DS9-WRONG-ROLE",
      "DS9-DECISION-TTL-EXPIRED",
      "DS9-AUTHORITY-CROSS-USE",
    ]) {
      expect(gate).toHaveTextContent(code);
    }
  });

  it("omits contestability control without case and source binding", async () => {
    const bound = renderGate(available);
    expect(
      await screen.findByRole("link", { name: /appeal here/i }),
    ).toHaveAttribute("href", appealHref);
    bound.unmount();

    for (const contestability of [
      null,
      {
        case_id: "case.fixture",
        source_ref: sourceRef,
        href: "/runs/run-1/case?source_kind=agent_action_authority",
      },
    ]) {
      const partial = renderGate({ ...available, contestability });
      await screen.findByTestId("human-decision-gate");
      expect(
        screen.queryByRole("link", { name: /appeal here/i }),
      ).not.toBeInTheDocument();
      partial.unmount();
    }
  });

  it("stale/offline submit requires online revalidation", async () => {
    let posts = 0;
    server.use(
      http.post("*/api/v1/runs/:runId/human-decisions", () => {
        posts += 1;
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    renderGate(available);
    expect(
      await screen.findByTestId("human-decision-gate"),
    ).toBeInTheDocument();
    act(() => onlineManager.setOnline(false));

    await waitFor(() =>
      expect(
        screen.queryByTestId("human-decision-gate"),
      ).not.toBeInTheDocument(),
    );
    expect(posts).toBe(0);

    act(() => onlineManager.setOnline(true));
    expect(
      await screen.findByTestId("human-decision-gate"),
    ).toBeInTheDocument();
    expect(posts).toBe(0);
  });

  it("removes captured authority and MACHINE bytes on an offline transition", async () => {
    renderGate(available);
    const gate = await screen.findByTestId("human-decision-gate");
    expect(
      within(gate).getByTestId("human-decision-gate-time-semantics"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("human-decision-machine-export"),
    ).toBeInTheDocument();

    act(() => onlineManager.setOnline(false));

    await waitFor(() =>
      expect(
        screen.queryByTestId("human-decision-gate"),
      ).not.toBeInTheDocument(),
    );
    expect(
      screen.queryByTestId("human-decision-machine-export"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("human-decision-gate-time-semantics"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /approve/i }),
    ).not.toBeInTheDocument();
  });

  it("removes the actionable gate after a content-bound durable receipt", async () => {
    let posts = 0;
    server.use(
      http.post("*/api/v1/runs/:runId/human-decisions", () => {
        posts += 1;
        return HttpResponse.json(
          {
            durable_event_id: "event-1",
            record: {},
            record_digest: digest("4"),
            record_ref: digest("4"),
            reservation_id: "reservation-1",
            reservation_version: 1,
            run_id: "run-1",
          },
          { status: 201 },
        );
      }),
    );
    renderGate(available);
    const gate = await screen.findByTestId("human-decision-gate");
    await userEvent.type(
      within(gate).getByLabelText(/accountability statement/i),
      "I accept accountability.",
    );
    await userEvent.type(
      within(gate).getByLabelText(/dissent/i),
      "No disconfirming evidence remains.",
    );

    await userEvent.click(
      within(gate).getByRole("button", { name: /approve/i }),
    );

    await waitFor(() => expect(posts).toBe(1));
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: /approve/i }),
      ).not.toBeInTheDocument(),
    );
  });
});
