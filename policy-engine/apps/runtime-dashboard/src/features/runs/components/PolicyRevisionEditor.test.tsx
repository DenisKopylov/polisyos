import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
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

const identity = vi.hoisted(() => ({
  tenant_id: "tenant-a",
  cell_id: "cell-a",
  user_id: "editor-a",
}));
vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => ({
    sessionGeneration: 1,
    user: identity,
    decision: { kind: "verified", can: () => true },
  }),
}));

const runId = initialPolicyRevision.document.run_id;
const route = `*/api/v1/control/policy-revisions/${runId}`;

describe("PolicyRevisionEditor", () => {
  afterEach(() => {
    identity.tenant_id = "tenant-a";
    identity.cell_id = "cell-a";
    identity.user_id = "editor-a";
    Object.defineProperty(navigator, "onLine", {
      configurable: true,
      value: true,
    });
  });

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

  it("keeps offline form edits local and blocks protected review", async () => {
    const preview = vi.fn();
    server.use(
      http.get(route, () => HttpResponse.json(initialPolicyRevision)),
      http.post(`${route}/preview`, () => {
        preview();
        return HttpResponse.json(policyRevisionPreview);
      }),
    );
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const days = await screen.findByRole("spinbutton", {
      name: "Maximum wait in days",
    });
    Object.defineProperty(navigator, "onLine", {
      configurable: true,
      value: false,
    });
    fireEvent.change(days, { target: { value: "12" } });
    expect(
      screen.getByText("Last verified edition while offline 1"),
    ).toBeVisible();
    expect(screen.getByText(/form changes are local/)).toBeVisible();
    expect(
      screen.getByText(/Download local changes before reconnecting/),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Review change" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Download local changes" }),
    ).toBeEnabled();
    expect(preview).not.toHaveBeenCalled();
  });

  it("retains an authenticated stale file for a deliberate rebase on the current edition", async () => {
    const preview = vi.fn();
    const confirmation = vi.fn();
    const current = {
      ...issuedPolicyRevision,
      document: {
        ...issuedPolicyRevision.document,
        title: "Current manager title",
      },
    };
    server.use(
      http.get(route, ({ request }) => {
        const historical =
          new URL(request.url).searchParams.get("revision") === "1";
        return HttpResponse.json(
          historical
            ? { ...initialPolicyRevision, current_edition: 2 }
            : current,
        );
      }),
      http.post(`${route}/preview`, async ({ request }) => {
        const body = (await request.json()) as { document: string };
        const submitted = JSON.parse(body.document);
        preview(submitted);
        if (submitted.base_edition === 1) {
          return HttpResponse.json(
            { code: "policy_revision_stale_base" },
            { status: 409 },
          );
        }
        return HttpResponse.json({
          ...policyRevisionPreview,
          before: current.document,
          after: submitted,
        });
      }),
      http.post(`${route}/confirm`, () => {
        confirmation();
        return HttpResponse.json(issuedPolicyRevision);
      }),
    );
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("Current edition 2");
    const contents = JSON.stringify({
      ...initialPolicyRevision.document,
      maximum_wait_days: 9,
    });
    const file = new File([contents], "offline.json", {
      type: "application/json",
    });
    Object.defineProperty(file, "arrayBuffer", {
      value: async () => new TextEncoder().encode(contents).buffer,
    });
    await user.upload(
      screen.getByLabelText("Review an edited JSON file"),
      file,
    );
    expect(
      await screen.findByText("Local file and current edition"),
    ).toBeVisible();
    expect(screen.getByText(/Current \/ local wait/)).toHaveTextContent(
      "20 / 9",
    );
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(20);
    expect(confirmation).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", {
        name: "Apply local values to current edition",
      }),
    ).toBeDisabled();
    await user.click(screen.getByRole("radio", { name: "Local file 9" }));
    await user.click(
      screen.getByRole("button", {
        name: "Apply local values to current edition",
      }),
    );
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(9);
    expect(screen.getByLabelText("Edition title")).toHaveValue(
      "Current manager title",
    );
    expect(confirmation).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Review change" }));
    await screen.findByRole("heading", { name: "Proposed change" });
    expect(preview).toHaveBeenLastCalledWith({
      ...current.document,
      maximum_wait_days: 9,
    });
    expect(confirmation).not.toHaveBeenCalled();
  });

  it("preserves an independent server title and refuses malformed or foreign local files", async () => {
    const current = {
      ...issuedPolicyRevision,
      document: {
        ...issuedPolicyRevision.document,
        title: "New server title",
        maximum_wait_days: 2,
      },
    };
    const historyReads = vi.fn();
    server.use(
      http.get(route, ({ request }) => {
        const historical =
          new URL(request.url).searchParams.get("revision") === "1";
        if (historical) historyReads();
        return HttpResponse.json(
          historical
            ? { ...initialPolicyRevision, current_edition: 2 }
            : current,
        );
      }),
      http.post(`${route}/preview`, async ({ request }) => {
        const body = (await request.json()) as { document: string };
        const malformed = body.document.includes('"run_id":"foreign","run_id"');
        return HttpResponse.json(
          {
            code: malformed
              ? "policy_revision_document_unbound"
              : "policy_revision_stale_base",
          },
          { status: 409 },
        );
      }),
    );
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("Current edition 2");
    const original = {
      ...initialPolicyRevision.document,
      maximum_wait_days: 9,
    };
    async function upload(contents: string) {
      const file = new File([contents], "candidate.json", {
        type: "application/json",
      });
      Object.defineProperty(file, "arrayBuffer", {
        value: async () => new TextEncoder().encode(contents).buffer,
      });
      await user.upload(
        screen.getByLabelText("Review an edited JSON file"),
        file,
      );
    }
    const foreign = JSON.stringify({ ...original, group: "foreign-group" });
    await upload(foreign);
    await screen.findByText(/Use an editable JSON file/);
    expect(
      screen.queryByRole("button", {
        name: "Apply local values to current edition",
      }),
    ).not.toBeInTheDocument();
    expect(historyReads).toHaveBeenCalledTimes(1);
    const malformed = JSON.stringify(original).replace(
      '"run_id":',
      '"run_id":"foreign","run_id":',
    );
    await upload(malformed);
    await screen.findByText(/Use an editable JSON file/);
    expect(historyReads).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByRole("button", {
        name: "Apply local values to current edition",
      }),
    ).not.toBeInTheDocument();
    await upload(JSON.stringify(original));
    await screen.findByText("Local file and current edition");
    const apply = screen.getByRole("button", {
      name: "Apply local values to current edition",
    });
    expect(apply).toBeEnabled();
    expect(
      screen.queryByRole("radio", { name: /Local file/ }),
    ).not.toBeInTheDocument();
    await user.click(apply);
    expect(screen.getByLabelText("Edition title")).toHaveValue(
      "New server title",
    );
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(9);
  });

  it("does not carry a retained candidate to another subject in the same session generation", async () => {
    let head = initialPolicyRevision;
    server.use(http.get(route, () => HttpResponse.json(head)));
    const queryClient = createTestQueryClient();
    const tree = () => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const view = render(tree());
    const days = await screen.findByRole("spinbutton", {
      name: "Maximum wait in days",
    });
    fireEvent.change(days, { target: { value: "9" } });
    head = issuedPolicyRevision;
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: ["runtime", "run", runId, "policy-revision"],
      });
    });
    expect(
      await screen.findByText("Local file and current edition"),
    ).toBeVisible();
    identity.user_id = "editor-b";
    view.rerender(tree());
    await screen.findByText("Current edition 2");
    expect(
      screen.queryByText("Local file and current edition"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(20);
  });
});
