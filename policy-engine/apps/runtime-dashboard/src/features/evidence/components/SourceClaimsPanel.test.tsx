import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { axe } from "vitest-axe";

import { renderWithProviders, waitForObservedAuthMe } from "@/test/render";
import { server } from "@/test/msw/server";

import { SourceClaimsPanel } from "./SourceClaimsPanel";

const privateResponse = { headers: { "cache-control": "no-store" } };

function factualClaim(id: string, numerator: number, revision: number) {
  return {
    claim: {
      claim_id: id,
      text: `Metered demand: ${numerator} per 100 households`,
      support_status: "supported",
      publishability: "internal_only",
      source_attribution: ["Controlled municipal register"],
      metadata: { source_claim_revision: revision },
    },
    scoped_result: {
      role: "factual",
      measure: "Metered demand",
      population: "Surveyed households",
      observation_window: { start: "2026-11-30", end: "2026-11-30" },
      numerator,
      denominator: 100,
      unit: "kg per household",
      applicability: "internal review",
    },
  };
}

describe("SourceClaimsPanel", () => {
  it("reads selected current and historical claims and clears revoked source results", async () => {
    let phase: "baseline" | "gap" | "updated" | "denied" = "baseline";
    const requests: string[] = [];
    server.use(
      http.get("*/api/v1/evidence/source-claims", () =>
        HttpResponse.json(
          { claim_ids: ["metered-current", "metered-history-v1"] },
          privateResponse,
        ),
      ),
      http.get("*/api/v1/evidence/source-claims/:claimId", ({ params }) => {
        const id = String(params.claimId);
        requests.push(id);
        if (phase === "denied") {
          return HttpResponse.json({ detail: "unavailable" }, { status: 403 });
        }
        if (id === "metered-history-v1") {
          return HttpResponse.json(factualClaim(id, 18, 1), privateResponse);
        }
        if (phase === "gap") {
          return HttpResponse.json(
            {
              claim: {
                claim_id: id,
                text: "Source assertion pending verification",
                support_status: "not_evaluable",
                publishability: "internal_only",
                metadata: { source_claim_revision: 1 },
              },
              scoped_result: null,
            },
            privateResponse,
          );
        }
        return HttpResponse.json(
          factualClaim(
            id,
            phase === "updated" ? 25 : 18,
            phase === "updated" ? 2 : 1,
          ),
          privateResponse,
        );
      }),
    );

    const user = userEvent.setup();
    const rendered = renderWithProviders(<SourceClaimsPanel />);
    await waitForObservedAuthMe(rendered.queryClient);
    await user.click(
      await screen.findByRole("button", { name: "View claims" }),
    );
    const selector = await screen.findByRole("combobox", { name: "Claim" });
    await user.selectOptions(selector, "metered-current");
    expect(
      await screen.findByText("Metered demand: 18 / 100 kg per household"),
    ).toBeVisible();
    expect(screen.getByText("Source revision 1")).toBeVisible();
    expect(
      screen.getByText(
        "The assessment reflects the last check. Epoch currentness is assessed separately.",
      ),
    ).toBeVisible();
    expect((await axe(rendered.container)).violations).toHaveLength(0);

    phase = "gap";
    await user.click(screen.getByRole("button", { name: "Check again" }));
    expect(
      await screen.findByText("Candidate evidence assessment: Not evaluable"),
    ).toBeVisible();
    expect(
      screen.queryByText("Metered demand: 18 / 100 kg per household"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("No supported result is available for this use."),
    ).toBeVisible();

    phase = "updated";
    await user.click(screen.getByRole("button", { name: "Check again" }));
    expect(
      await screen.findByText("Metered demand: 25 / 100 kg per household"),
    ).toBeVisible();
    expect(screen.getByText("Source revision 2")).toBeVisible();
    await user.selectOptions(selector, "metered-history-v1");
    expect(
      await screen.findByText("Metered demand: 18 / 100 kg per household"),
    ).toBeVisible();
    expect(screen.getByText("Source revision 1")).toBeVisible();

    phase = "denied";
    await user.click(screen.getByRole("button", { name: "Check again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The source claim is unavailable",
    );
    expect(
      screen.queryByText("Metered demand: 18 / 100 kg per household"),
    ).not.toBeInTheDocument();
    await waitFor(() =>
      expect(requests).toEqual([
        "metered-current",
        "metered-current",
        "metered-current",
        "metered-history-v1",
        "metered-history-v1",
      ]),
    );
  });

  it("refuses an unsupported result returned with a positive value", async () => {
    server.use(
      http.get("*/api/v1/evidence/source-claims", () =>
        HttpResponse.json({ claim_ids: ["metered-current"] }, privateResponse),
      ),
      http.get("*/api/v1/evidence/source-claims/:claimId", () => {
        const body = factualClaim("metered-current", 18, 1);
        body.claim.support_status = "not_evaluable";
        return HttpResponse.json(body, privateResponse);
      }),
    );
    const user = userEvent.setup();
    const rendered = renderWithProviders(<SourceClaimsPanel />);
    await waitForObservedAuthMe(rendered.queryClient);
    await user.click(
      await screen.findByRole("button", { name: "View claims" }),
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Claim" }),
      "metered-current",
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The source claim is unavailable",
    );
    expect(
      screen.queryByText("Metered demand: 18 / 100 kg per household"),
    ).not.toBeInTheDocument();
  });
});
