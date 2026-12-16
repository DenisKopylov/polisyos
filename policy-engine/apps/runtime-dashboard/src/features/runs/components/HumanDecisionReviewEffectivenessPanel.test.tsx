import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { Route, Routes } from "react-router-dom";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import uk from "@/shared/i18n/locales/uk.json" with { type: "json" };
import CaseWorkspacePage from "@/features/runs/routes/CaseWorkspacePage";
import { runPaperPacketFixture } from "@/test/fixtures/runPaper";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/msw/server";
import {
  humanDecisionReviewEffectivenessFixture,
  humanDecisionSourceRef,
  producerMissingHumanDecisionGate,
} from "@/test/fixtures/humanDecision";

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/app/authz/AuthzProvider")>();
  return {
    ...actual,
    useAuthzDecision: () => ({
      can: (permission: string) =>
        ["runs.review", "runs.human_decisions.create"].includes(permission),
      kind: "verified",
    }),
  };
});

const sourceRef = humanDecisionSourceRef;

describe("HumanDecisionReviewEffectivenessPanel", () => {
  it.each([null, "Затверджено", "Можна публікувати"])(
    "keeps an incomplete review and absent submission under Ukrainian caption %s",
    async (caption) => {
      const { review } = uk.pages.runs.report.humanDecision;
      const original = review.title;
      const locale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      const report = humanDecisionReviewEffectivenessFixture();
      const packet = producerMissingHumanDecisionGate();
      try {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
        review.title = caption ?? original;
        let reads = 0;
        server.use(
          http.get("*/api/v1/runs/:runId/case-inspection", () =>
            HttpResponse.json(runPaperPacketFixture()),
          ),
          http.get("*/api/v1/runs/:runId/human-decision-gate", () =>
            HttpResponse.json(packet),
          ),
          http.get(
            "*/api/v1/runs/:runId/human-decisions/review-effectiveness",
            () => {
              reads += 1;
              return HttpResponse.json(report);
            },
          ),
        );

        renderWithProviders(
          <Routes>
            <Route path="/runs/:runId/case" element={<CaseWorkspacePage />} />
          </Routes>,
          {
            initialEntries: [
              `/runs/run-1/case?source_kind=agent_action_authority&source_ref=${encodeURIComponent(sourceRef)}&action_kind=data_request`,
            ],
          },
        );

        await waitFor(() => expect(reads).toBe(1));
        const panel = await screen.findByTestId(
          "human-decision-review-effectiveness",
        );
        expect(
          within(panel).getByRole("heading", { name: original }),
        ).toBeVisible();
        const elevated = /Затверджено|Можна публікувати/u;
        expect(panel).not.toHaveTextContent(elevated);
        expect(
          within(panel).queryByRole("heading", { name: elevated }),
        ).not.toBeInTheDocument();
        expect(panel).toHaveTextContent("incomplete");
        expect(panel).toHaveTextContent("partial");
        for (const purpose of [
          ...report.authoritative_for,
          ...report.may_not_use_for,
        ]) {
          expect(within(panel).getByText(purpose)).toBeVisible();
        }
        const gate = await screen.findByTestId("human-decision-gate");
        expect(gate).toHaveTextContent("producer_missing");
        expect(gate).toHaveTextContent("DS9-DECISION-PRODUCER-MISSING");
        expect(within(gate).queryByRole("button")).not.toBeInTheDocument();
        expect(within(panel).queryByRole("button")).not.toBeInTheDocument();
        expect(panel).toHaveTextContent(
          "human_decision_review_coverage_incomplete",
        );
        expect(
          within(panel).queryByText(/^effective$/i),
        ).not.toBeInTheDocument();
      } finally {
        review.title = original;
        if (locale === null) window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        else window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      }
    },
  );
});
