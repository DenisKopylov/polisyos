import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { Link, MemoryRouter } from "react-router-dom";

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
  canEdit: true,
}));
vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => ({
    sessionGeneration: 1,
    user: identity,
    decision: {
      kind: "verified",
      can: (permission: string) =>
        permission !== "runs.launch" || identity.canEdit,
    },
  }),
}));

const runId = initialPolicyRevision.document.run_id;
const route = `*/api/v1/control/policy-revisions/${runId}`;
const branchLocator = {
  artifact_id: `sha256:${"7".repeat(64)}`,
  manifest_profile_sha256: `sha256:${"8".repeat(64)}`,
};

function savedBranch(document: typeof initialPolicyRevision.document) {
  return {
    branch: branchLocator,
    author: "editor-a",
    recorded_at: "2026-12-03T12:00:00Z",
    before: initialPolicyRevision.document,
    after: document,
    current_edition: 2,
    resolved_editions: [],
    authority_purpose: "local_candidate_design",
  };
}

describe("PolicyRevisionEditor", () => {
  afterEach(() => {
    identity.tenant_id = "tenant-a";
    identity.cell_id = "cell-a";
    identity.user_id = "editor-a";
    identity.canEdit = true;
    Object.defineProperty(navigator, "onLine", {
      configurable: true,
      value: true,
    });
  });

  it("previews, lets the editor decline, then confirms a material edit and reads its exact predecessor", async () => {
    const sourceBasis = {
      case_id: "district-access",
      comparison_version: "district-comparison/v1",
      rule_title: "District eligibility",
      rule_revision: "2",
      rule_text: "Residents may submit a request at the north office.",
      measurement_version: "observed-delivery/v1",
      measurement_unit: "case",
      numerator: "completed_cases",
      denominator: "source_population",
      effective_on: "2026-01-01",
      known_on: "2026-01-20",
      observed_through: "2026-01-16",
      horizon_on: "2026-01-22",
      previous_stage_planned_days: 2,
      sources: [
        { role: "current_rule", ...initialPolicyRevision.document.base },
      ],
    } as const;
    const original = {
      ...initialPolicyRevision,
      comparison_basis: sourceBasis,
    };
    const issued = {
      ...issuedPolicyRevision,
      comparison_basis: {
        ...sourceBasis,
        sources: [
          {
            role: "current_rule",
            ...initialPolicyRevision.document.base,
          },
          {
            role: "described_process",
            ...issuedPolicyRevision.document.base,
          },
        ],
      },
    } as const;
    let head: typeof original | typeof issued = original;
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
                ...original,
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
        head = issued;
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

    expect(
      await within(
        await screen.findByTestId("policy-revision-editor"),
      ).findByText("Current edition 2"),
    ).toBeVisible();
    const printedEdition = screen.getByTestId("policy-revision-print");
    expect(printedEdition).not.toBeVisible();
    expect(printedEdition).toHaveTextContent("Current edition 2");
    const basis = screen.getByTestId("policy-revision-calculation-basis");
    const disclosure = within(basis).getByText("Calculation basis", {
      selector: "summary",
    });
    expect(basis).not.toHaveAttribute("open");
    await user.click(disclosure);
    expect(basis).toHaveAttribute("open");
    expect(basis).toHaveTextContent(sourceBasis.rule_text);
    expect(basis).toHaveTextContent("0 out of 250 cases");
    expect(basis).toHaveTextContent(
      issuedPolicyRevision.comparison.manifest_profile_sha256,
    );
    expect(basis).toHaveTextContent(
      issuedPolicyRevision.document.base.manifest_profile_sha256,
    );
    expect(
      within(printedEdition).getByText("Calculation basis"),
    ).toHaveAttribute(
      "href",
      `${window.location.origin}/runs/${runId}/overview?surface=case&policyRevision=2#policy-revision-calculation-basis`,
    );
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
    expect(
      await within(
        await screen.findByTestId("policy-revision-editor"),
      ).findByText("Historical edition 1"),
    ).toBeVisible();
    expect(read).toHaveBeenCalledWith("1", "no-store");
    const previousBasis = screen.getByTestId(
      "policy-revision-calculation-basis",
    );
    expect(previousBasis).not.toHaveAttribute("open");
    await user.click(within(previousBasis).getByText("Calculation basis"));
    expect(previousBasis).toHaveTextContent("180 out of 250 cases");
    expect(previousBasis).toHaveTextContent(
      initialPolicyRevision.comparison.manifest_profile_sha256,
    );
    expect(previousBasis).not.toHaveTextContent(
      issuedPolicyRevision.document.base.manifest_profile_sha256,
    );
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
    expect(
      await within(
        await screen.findByTestId("policy-revision-editor"),
      ).findByText("Current edition 2"),
    ).toBeVisible();
  });

  it("opens and focuses the calculation basis from the pinned edition link", async () => {
    const read = vi.fn();
    server.use(
      http.get(route, ({ request }) => {
        read(new URL(request.url).searchParams.get("revision"));
        return HttpResponse.json(issuedPolicyRevision);
      }),
    );
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter
          initialEntries={[
            `/runs/${runId}/overview?policyRevision=2#policy-revision-calculation-basis`,
          ]}
        >
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const basis = await screen.findByTestId(
      "policy-revision-calculation-basis",
    );
    expect(read).toHaveBeenCalledWith("2");
    expect(basis).toHaveAttribute("open");
    expect(within(basis).getByText("Calculation basis")).toHaveFocus();
    expect(basis).toHaveTextContent(
      "The verified calculation basis is unavailable in this edition.",
    );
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
      within(await screen.findByTestId("policy-revision-editor")).getByText(
        "Last verified edition while offline 1",
      ),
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
    const previewBody = vi.fn();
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
        previewBody(body);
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
      http.post(`${route}/branches`, async ({ request }) => {
        const body = (await request.json()) as { document: string };
        return HttpResponse.json(savedBranch(JSON.parse(body.document)));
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
    await within(
      await screen.findByTestId("policy-revision-editor"),
    ).findByText("Current edition 2");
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
      screen.getByText(/record a decision to keep the current values/),
    ).toBeVisible();
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(20);
    expect(confirmation).not.toHaveBeenCalled();
    expect(
      screen.getByRole("link", { name: "Open or share this saved candidate" }),
    ).toHaveAttribute(
      "href",
      `/runs/${runId}/overview?policyBranch=${encodeURIComponent(branchLocator.artifact_id)}&policyBranchProfile=${encodeURIComponent(branchLocator.manifest_profile_sha256)}`,
    );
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
    expect(previewBody).toHaveBeenLastCalledWith({
      origin: "form",
      document: JSON.stringify({ ...current.document, maximum_wait_days: 9 }),
      source_branch: branchLocator,
    });
    expect(confirmation).not.toHaveBeenCalled();
  });

  it("keeps the signed file candidate and retries the same request after a 503", async () => {
    const current = issuedPolicyRevision;
    const candidate = {
      ...initialPolicyRevision.document,
      maximum_wait_days: 9,
    };
    const grant = {
      artifact_id: `sha256:${"a".repeat(64)}`,
      manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
    };
    let authorityAvailable = false;
    const retain = vi.fn();
    server.use(
      http.get(route, ({ request }) =>
        HttpResponse.json(
          new URL(request.url).searchParams.get("revision") === "1"
            ? { ...initialPolicyRevision, current_edition: 2 }
            : current,
        ),
      ),
      http.post(`${route}/branches`, async ({ request }) => {
        retain(await request.json());
        if (!authorityAvailable)
          return HttpResponse.json(
            { code: "organization_authority_unavailable" },
            { status: 503 },
          );
        return HttpResponse.json({
          ...savedBranch(candidate),
          offline_grant: grant,
        });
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
    const editor = within(await screen.findByTestId("policy-revision-editor"));
    await editor.findByText("Current edition 2");
    const contents = JSON.stringify({
      schema_version: "policy_revision.offline_document.v1",
      grant,
      document: candidate,
    });
    const file = new File([contents], "signed-offline.json", {
      type: "application/json",
    });
    Object.defineProperty(file, "arrayBuffer", {
      value: async () => new TextEncoder().encode(contents).buffer,
    });
    await user.upload(
      screen.getByLabelText("Review an edited JSON file"),
      file,
    );

    await screen.findByText(
      "Current authority could not be checked. The current edition is unchanged. This file remains a candidate on this page. Retry the same candidate when authority is available.",
    );
    const local = screen.getByRole("region", {
      name: "Local file and current edition",
    });
    expect(local).toHaveTextContent("20 / 9");
    expect(editor.getByText("Current edition 2")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Retry the same offline candidate" }),
    ).toBeEnabled();
    expect(retain).toHaveBeenCalledExactlyOnceWith({
      origin: "offline_reconnect",
      document: JSON.stringify(candidate),
      offline_grant: grant,
    });

    authorityAvailable = true;
    await user.click(
      screen.getByRole("button", { name: "Retry the same offline candidate" }),
    );
    await screen.findByText(
      "The offline candidate is saved. Review it against the current edition.",
    );
    expect(retain).toHaveBeenCalledTimes(2);
    expect(retain.mock.calls[1]?.[0]).toEqual(retain.mock.calls[0]?.[0]);
    expect(editor.getByText("Current edition 2")).toBeVisible();
  });

  it("reconnects the signed file and confirms a keep decision for the exact candidate", async () => {
    const current = issuedPolicyRevision;
    const keepPreview = {
      ...policyRevisionPreview,
      before: current.document,
      after: current.document,
      effect: "unchanged",
    };
    const grant = {
      artifact_id: `sha256:${"a".repeat(64)}`,
      manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
    };
    const candidate = {
      ...initialPolicyRevision.document,
      maximum_wait_days: 9,
    };
    const retain = vi.fn();
    const review = vi.fn();
    const confirm = vi.fn();
    server.use(
      http.get(route, ({ request }) =>
        HttpResponse.json(
          new URL(request.url).searchParams.get("revision") === "1"
            ? { ...initialPolicyRevision, current_edition: 2 }
            : current,
        ),
      ),
      http.post(`${route}/branches`, async ({ request }) => {
        retain(await request.json());
        return HttpResponse.json({
          ...savedBranch(candidate),
          offline_grant: grant,
        });
      }),
      http.post(`${route}/preview`, async ({ request }) => {
        review(await request.json());
        return HttpResponse.json(keepPreview);
      }),
      http.post(`${route}/confirm`, async ({ request }) => {
        confirm(await request.json());
        return HttpResponse.json(current);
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
    await within(
      await screen.findByTestId("policy-revision-editor"),
    ).findByText("Current edition 2");
    const contents = JSON.stringify({
      schema_version: "policy_revision.offline_document.v1",
      grant,
      document: candidate,
    });
    const file = new File([contents], "signed-offline.json", {
      type: "application/json",
    });
    Object.defineProperty(file, "arrayBuffer", {
      value: async () => new TextEncoder().encode(contents).buffer,
    });
    await user.upload(
      screen.getByLabelText("Review an edited JSON file"),
      file,
    );
    await screen.findByText(
      "The offline candidate is saved. Review it against the current edition.",
    );
    expect(retain).toHaveBeenCalledExactlyOnceWith({
      origin: "offline_reconnect",
      document: JSON.stringify(candidate),
      offline_grant: grant,
    });
    expect(review).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: "Keep current values" }),
    );
    await screen.findByText(/Confirm to keep the current edition/);
    expect(review).toHaveBeenCalledExactlyOnceWith({
      origin: "form",
      source_branch: branchLocator,
      document: JSON.stringify(current.document),
    });
    expect(confirm).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Confirm revision" }));
    await screen.findByText(
      "Your decision to keep the current edition was recorded.",
    );
    expect(confirm).toHaveBeenCalledExactlyOnceWith(keepPreview.preview);
    expect(
      within(await screen.findByTestId("policy-revision-editor")).getByText(
        "Current edition 2",
      ),
    ).toBeVisible();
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
    const retain = vi.fn();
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
      http.post(`${route}/branches`, async ({ request }) => {
        const body = (await request.json()) as { document: string };
        retain();
        return HttpResponse.json(savedBranch(JSON.parse(body.document)));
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
    await within(
      await screen.findByTestId("policy-revision-editor"),
    ).findByText("Current edition 2");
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
    expect(retain).not.toHaveBeenCalled();
    const malformed = JSON.stringify(original).replace(
      '"run_id":',
      '"run_id":"foreign","run_id":',
    );
    await upload(malformed);
    await screen.findByText(/Use an editable JSON file/);
    expect(historyReads).toHaveBeenCalledTimes(1);
    expect(retain).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", {
        name: "Apply local values to current edition",
      }),
    ).not.toBeInTheDocument();
    await upload(JSON.stringify(original));
    await screen.findByText("Local file and current edition");
    expect(retain).toHaveBeenCalledTimes(1);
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

  it("reopens the exact saved candidate for an enrolled reader and refuses revoked access", async () => {
    identity.canEdit = false;
    const readBranch = vi.fn();
    const local = { ...initialPolicyRevision.document, maximum_wait_days: 9 };
    server.use(
      http.get(route, () => HttpResponse.json(issuedPolicyRevision)),
      http.get(`${route}/branches`, ({ request }) => {
        const url = new URL(request.url);
        readBranch(url.searchParams, request.cache);
        return HttpResponse.json(savedBranch(local));
      }),
    );
    const params = new URLSearchParams({
      policyBranch: branchLocator.artifact_id,
      policyBranchProfile: branchLocator.manifest_profile_sha256,
    });
    const entry = `/runs/${runId}?${params}`;
    const tree = () => (
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter initialEntries={[entry]}>
          <LocaleProvider>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const mounted = render(tree());
    expect(
      await screen.findByText(/This candidate is saved for enrolled readers/),
    ).toBeVisible();
    expect(
      screen.getByText("No confirmed edition uses this saved candidate yet."),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Review change" }),
    ).toBeDisabled();
    expect(readBranch).toHaveBeenCalledTimes(1);
    const [query, cache] = readBranch.mock.calls[0] as [
      URLSearchParams,
      string,
    ];
    expect(Object.fromEntries(query)).toEqual(branchLocator);
    expect(cache).toBe("no-store");

    mounted.unmount();
    server.use(
      http.get(`${route}/branches`, () =>
        HttpResponse.json(
          { code: "policy_revision_forbidden" },
          { status: 403 },
        ),
      ),
    );
    render(tree());
    expect(
      await screen.findByText(/This saved candidate is unavailable/),
    ).toBeVisible();
    expect(
      screen.queryByText(/This candidate is saved/),
    ).not.toBeInTheDocument();
  });

  it("does not substitute a retained edit when a different saved candidate is opened", async () => {
    const other = {
      artifact_id: `sha256:${"9".repeat(64)}`,
      manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
    };
    function branchEntry(branch: typeof branchLocator) {
      const params = new URLSearchParams({
        policyBranch: branch.artifact_id,
        policyBranchProfile: branch.manifest_profile_sha256,
      });
      return `/runs/${runId}?${params}`;
    }
    server.use(
      http.get(route, () => HttpResponse.json(issuedPolicyRevision)),
      http.get(`${route}/branches`, ({ request }) => {
        const selected = new URL(request.url).searchParams.get("artifact_id");
        const isOther = selected === other.artifact_id;
        return HttpResponse.json({
          ...savedBranch({
            ...initialPolicyRevision.document,
            maximum_wait_days: isOther ? 5 : 9,
          }),
          branch: isOther ? other : branchLocator,
        });
      }),
    );
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter initialEntries={[branchEntry(branchLocator)]}>
          <LocaleProvider>
            <Link to={branchEntry(other)}>Open another saved candidate</Link>
            <PolicyRevisionEditor runId={runId} />
          </LocaleProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText(/Current \/ local wait/);
    await user.click(screen.getByRole("radio", { name: "Local file 9" }));
    await user.click(
      screen.getByRole("button", {
        name: "Apply local values to current edition",
      }),
    );
    await user.click(
      screen.getByRole("link", { name: "Open another saved candidate" }),
    );
    expect(await screen.findByText(/Current \/ local wait/)).toHaveTextContent(
      "20 / 5",
    );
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
    await within(
      await screen.findByTestId("policy-revision-editor"),
    ).findByText("Current edition 2");
    expect(
      screen.queryByText("Local file and current edition"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("spinbutton", { name: "Maximum wait in days" }),
    ).toHaveValue(20);
  });
});
