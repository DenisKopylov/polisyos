import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { createMemoryRouter, RouterProvider } from "react-router-dom";

import { RuntimeApiRequestError } from "@/api/http";
import { queryClient as routeQueryClient } from "@/api/queryClient";
import { setAuthAccessToken } from "@/app/auth/authSession";
import { RouteErrorElement } from "@/app/routes/RouteErrorElement";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { createAppRenderHarness, waitForObservedAuthMe } from "@/test/render";

import { evidenceRoute } from "./route";

const noStore = { headers: { "cache-control": "no-store" } };

function renderEvidenceWithLoaderFailure(status: number) {
  vi.spyOn(routeQueryClient, "fetchQuery").mockRejectedValue(
    new RuntimeApiRequestError(null, status, "Evidence data refused"),
  );
  const router = createMemoryRouter(
    [
      {
        path: "/",
        errorElement: <RouteErrorElement />,
        children: [evidenceRoute],
      },
    ],
    { initialEntries: ["/evidence"] },
  );
  const { queryClient, baseWrapper: Providers } = createAppRenderHarness();
  return {
    queryClient,
    ...render(
      <Providers>
        <RouterProvider router={router} />
      </Providers>,
    ),
  };
}

describe("Evidence scoped source reader after route refusal", () => {
  beforeEach(() => setAuthAccessToken(null));
  afterEach(() => vi.restoreAllMocks());

  it("keeps the refused workspace closed while an independently authorized user reads the selected claim", async () => {
    let selectedReads = 0;
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json(TEST_AUTH_ME_RESPONSE),
      ),
      http.get("*/api/v1/evidence/source-claims", () => {
        selectedReads += 1;
        return HttpResponse.json({ claim_ids: ["metered-current"] }, noStore);
      }),
      http.get("*/api/v1/evidence/source-claims/metered-current", () =>
        HttpResponse.json(
          {
            claim: {
              claim_id: "metered-current",
              text: "Reviewed register statement",
              support_status: "supported",
              publishability: "internal_only",
              metadata: {},
            },
            scoped_result: {
              role: "factual",
              measure: "Metered demand",
              population: "Observed households",
              observation_window: { start: "2026-11-30", end: "2026-11-30" },
              numerator: 18,
              denominator: 100,
              unit: "kg per household",
              applicability: "internal review",
            },
          },
          noStore,
        ),
      ),
    );
    const user = userEvent.setup();
    const view = renderEvidenceWithLoaderFailure(403);
    await waitForObservedAuthMe(view.queryClient);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "You do not have permission to perform this action.",
    );
    expect(screen.queryByTestId("evidence-page")).not.toBeInTheDocument();
    expect(selectedReads).toBe(0);
    await user.click(
      await screen.findByRole("button", { name: "View claims" }),
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Claim" }),
      "metered-current",
    );
    expect(
      await screen.findByText("Metered demand: 18 / 100 kg per household"),
    ).toBeVisible();
    expect(selectedReads).toBe(1);
    expect(screen.queryByTestId("evidence-page")).not.toBeInTheDocument();
  });

  it("does not request selected claims without the review permission", async () => {
    let selectedReads = 0;
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({
          ...TEST_AUTH_ME_RESPONSE,
          permissions: TEST_AUTH_ME_RESPONSE.permissions.filter(
            (permission) => permission !== "runs.review",
          ),
        }),
      ),
      http.get("*/api/v1/evidence/source-claims", () => {
        selectedReads += 1;
        return HttpResponse.json({ claim_ids: ["metered-current"] }, noStore);
      }),
    );
    const view = renderEvidenceWithLoaderFailure(403);
    await waitForObservedAuthMe(view.queryClient);
    await screen.findByRole("alert");
    expect(screen.queryByTestId("source-claims-panel")).not.toBeInTheDocument();
    expect(selectedReads).toBe(0);
  });

  it("does not request selected claims without Evidence workspace access", async () => {
    let selectedReads = 0;
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({
          ...TEST_AUTH_ME_RESPONSE,
          permissions: TEST_AUTH_ME_RESPONSE.permissions.filter(
            (permission) => permission !== "evidence.view",
          ),
        }),
      ),
      http.get("*/api/v1/evidence/source-claims", () => {
        selectedReads += 1;
        return HttpResponse.json({ claim_ids: ["metered-current"] }, noStore);
      }),
    );
    const view = renderEvidenceWithLoaderFailure(403);
    await waitForObservedAuthMe(view.queryClient);
    await screen.findByRole("alert");
    expect(screen.queryByTestId("source-claims-panel")).not.toBeInTheDocument();
    expect(selectedReads).toBe(0);
  });

  it("does not show a claim when its own collection request is refused", async () => {
    let itemReads = 0;
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json(TEST_AUTH_ME_RESPONSE),
      ),
      http.get("*/api/v1/evidence/source-claims", () =>
        HttpResponse.json({ detail: "not allowed" }, { status: 403 }),
      ),
      http.get("*/api/v1/evidence/source-claims/:claimId", () => {
        itemReads += 1;
        return HttpResponse.json({});
      }),
    );
    const user = userEvent.setup();
    const view = renderEvidenceWithLoaderFailure(403);
    await waitForObservedAuthMe(view.queryClient);
    await user.click(
      await screen.findByRole("button", { name: "View claims" }),
    );
    expect(
      await screen.findByText(
        "The source claim is unavailable. Check access and try again.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("combobox", { name: "Claim" }),
    ).not.toBeInTheDocument();
    expect(itemReads).toBe(0);
  });

  it("does not request selected claims without a verified identity", async () => {
    let identityReads = 0;
    let selectedReads = 0;
    server.use(
      http.get("*/api/v1/auth/me", () => {
        identityReads += 1;
        return HttpResponse.json(
          { detail: "unauthenticated" },
          { status: 401 },
        );
      }),
      http.get("*/api/v1/evidence/source-claims", () => {
        selectedReads += 1;
        return HttpResponse.json({ claim_ids: ["metered-current"] }, noStore);
      }),
    );
    renderEvidenceWithLoaderFailure(403);
    await waitFor(() => expect(identityReads).toBeGreaterThan(0));
    await screen.findByRole("alert");
    expect(screen.queryByTestId("source-claims-panel")).not.toBeInTheDocument();
    expect(selectedReads).toBe(0);
  });

  it("keeps a 401 on the original route error path", async () => {
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json(TEST_AUTH_ME_RESPONSE),
      ),
    );
    const view = renderEvidenceWithLoaderFailure(401);
    await waitForObservedAuthMe(view.queryClient);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Sign in to verify access to this workspace.",
    );
    expect(screen.queryByTestId("source-claims-panel")).not.toBeInTheDocument();
  });
});
