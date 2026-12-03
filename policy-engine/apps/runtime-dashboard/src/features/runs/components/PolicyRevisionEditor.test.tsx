import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import {
  initialPolicyRevision,
  issuedPolicyRevision,
  policyRevisionPreview,
} from "@/test/fixtures/policyRevision";
import { server } from "@/test/msw/server";
import { createTestQueryClient } from "@/test/queryClient";

import { PolicyRevisionEditor } from "./PolicyRevisionEditor";

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => ({
    sessionGeneration: 1,
    decision: { kind: "verified", can: () => true },
  }),
}));

const runId = initialPolicyRevision.document.run_id;
const route = `*/api/v1/control/policy-revisions/${runId}`;

describe("PolicyRevisionEditor", () => {
  it("previews, lets the editor decline, then confirms a material edit and reads its exact predecessor", async () => {
    let head = initialPolicyRevision;
    const read = vi.fn();
    const preview = vi.fn();
    const confirm = vi.fn();
    server.use(
      http.get(route, ({ request }) => {
        const number = new URL(request.url).searchParams.get("revision");
        read(number, request.cache);
        return HttpResponse.json(
          number === "1"
            ? {
                ...initialPolicyRevision,
                current_edition: head.current_edition,
                can_edit: false,
              }
            : head,
        );
      }),
      http.post(`${route}/preview`, async ({ request }) => {
        preview(await request.json());
        return HttpResponse.json(policyRevisionPreview);
      }),
      http.post(`${route}/confirm`, async ({ request }) => {
        confirm(await request.json());
        head = issuedPolicyRevision;
        return HttpResponse.json(head);
      }),
    );
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter initialEntries={[`/runs/${runId}?surface=case`]}>
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const panel = await screen.findByRole("region", {
      name: "Policy revision",
    });
    expect(panel).toHaveTextContent("Current edition 1");
    const days = within(panel).getByRole("spinbutton", {
      name: "Maximum wait in days",
    });
    const review = within(panel).getByRole("button", { name: "Review change" });
    expect(days).toHaveValue(2);
    expect(days).not.toHaveAttribute("readonly");
    fireEvent.change(days, { target: { value: "20" } });
    await user.click(review);
    const proposal = await screen.findByRole("heading", {
      name: "Proposed change",
    });
    expect(proposal).toHaveFocus();
    expect(preview).toHaveBeenCalledWith({
      origin: "form",
      document: JSON.stringify(policyRevisionPreview.after),
    });
    expect(panel).toHaveTextContent(
      "Maximum wait in days changes from 2 to 20.",
    );
    expect(panel).toHaveTextContent("north · resident · counter");
    expect(panel).toHaveTextContent("Case reviewers, Decision readers");
    expect(confirm).not.toHaveBeenCalled();
    await user.click(
      within(panel).getByRole("button", { name: "Decline change" }),
    );
    expect(panel).toHaveTextContent("The proposed change was declined.");
    expect(review).toHaveFocus();
    expect(confirm).not.toHaveBeenCalled();
    await user.keyboard("{Enter}");
    await screen.findByRole("heading", { name: "Proposed change" });
    await user.tab();
    expect(
      within(panel).getByRole("button", { name: "Confirm revision" }),
    ).toHaveFocus();
    await user.keyboard("{Enter}");

    expect(await screen.findByText("Current edition 2")).toBeVisible();
    expect(confirm).toHaveBeenCalledExactlyOnceWith(
      policyRevisionPreview.preview,
    );
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(20);
    const previous = screen.getByRole("link", {
      name: "Open previous edition",
    });
    expect(previous).toHaveAttribute(
      "href",
      `/runs/${runId}?surface=case&policyRevision=1`,
    );
    await user.click(previous);
    expect(await screen.findByText("Historical edition 1")).toBeVisible();
    expect(read).toHaveBeenCalledWith("1", "no-store");
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(2);
    const disabled = screen.getByRole("button", { name: "Review change" });
    expect(disabled).toBeDisabled();
    expect(disabled).toHaveAccessibleDescription(
      "Open the current edition to propose a change.",
    );
    await user.click(
      screen.getByRole("link", { name: "Open current edition" }),
    );
    expect(await screen.findByText("Current edition 2")).toBeVisible();
  });
});
