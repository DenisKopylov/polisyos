import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";

import { RuntimeApiRequestError } from "@/api/http";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { initialPolicyRevision } from "@/test/fixtures/policyRevision";
import { createTestQueryClient } from "@/test/queryClient";

const { read, readEdition, identity } = vi.hoisted(() => ({
  read: vi.fn(),
  readEdition: vi.fn(),
  identity: { canView: true, workspaceEnabled: true, userId: "reader-a" },
}));
vi.mock("@/features/runs/api/policyRevision", () => ({
  readPolicyRevisionBranch: read,
  readPolicyRevision: readEdition,
}));
vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => ({
    status: "ready",
    sessionGeneration: 1,
    user: {
      tenant_id: "tenant-a",
      cell_id: "cell-a",
      user_id: identity.userId,
    },
    decision: { kind: "verified", can: () => identity.canView },
  }),
}));
vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: () => ({
    flags: { enableRunsWorkspace: identity.workspaceEnabled },
  }),
}));

import { RunDetailErrorElement } from "./RunDetailErrorElement";

const runId = initialPolicyRevision.document.run_id;
const locator = {
  artifact_id: `sha256:${"7".repeat(64)}`,
  manifest_profile_sha256: `sha256:${"8".repeat(64)}`,
};
const search = new URLSearchParams({
  policyBranch: locator.artifact_id,
  policyBranchProfile: locator.manifest_profile_sha256,
});
const branch = {
  branch: locator,
  author: "editor-a",
  recorded_at: "2026-12-03T12:00:00Z",
  before: initialPolicyRevision.document,
  after: { ...initialPolicyRevision.document, maximum_wait_days: 9 },
  current_edition: 2,
  resolved_editions: [2],
  authority_purpose: "local_candidate_design",
};

function renderFailure(entry: string, status = 403) {
  const router = createMemoryRouter(
    [
      {
        path: "/runs/:runId/overview",
        loader: () => {
          throw new RuntimeApiRequestError(null, status, "Denied");
        },
        element: <p>Broad run content</p>,
        errorElement: <RunDetailErrorElement />,
      },
    ],
    { initialEntries: [entry] },
  );
  return render(
    <QueryClientProvider client={createTestQueryClient()}>
      <LocaleProvider>
        <RouterProvider router={router} />
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

describe("protected branch route fallback", () => {
  beforeEach(() => {
    identity.canView = true;
    identity.workspaceEnabled = true;
    identity.userId = "reader-a";
    read.mockReset().mockResolvedValue(branch);
  });

  it("opens only the exact before and candidate for an enrolled reader", async () => {
    renderFailure(`/runs/${runId}/overview?${search}`);
    const panel = await screen.findByTestId("protected-policy-branch");
    expect(read).toHaveBeenCalledExactlyOnceWith(runId, locator);
    expect(
      within(panel).getByRole("region", { name: "Original edition" }),
    ).toHaveTextContent("Maximum wait in days: 2");
    expect(
      within(panel).getByRole("region", { name: "Saved candidate" }),
    ).toHaveTextContent("Maximum wait in days: 9");
    expect(panel).toHaveTextContent("Recorded in editions: 2");
    expect(screen.queryByText("Broad run content")).not.toBeInTheDocument();
    expect(
      within(panel).queryByRole("button", { name: /confirm/i }),
    ).not.toBeInTheDocument();
  });

  it("does not reveal a candidate when the protected read is refused or mismatched", async () => {
    read.mockRejectedValueOnce(new RuntimeApiRequestError(null, 403, "Denied"));
    const view = renderFailure(`/runs/${runId}/overview?${search}`);
    expect(
      await screen.findByText(/This saved candidate is unavailable/),
    ).toBeVisible();
    expect(
      screen.queryByTestId("protected-policy-branch"),
    ).not.toBeInTheDocument();
    view.unmount();
    read.mockResolvedValueOnce({
      ...branch,
      after: { ...branch.after, group: "foreign" },
    });
    renderFailure(`/runs/${runId}/overview?${search}`);
    expect(
      await screen.findByText(/This saved candidate is unavailable/),
    ).toBeVisible();
    expect(
      screen.queryByTestId("protected-policy-branch"),
    ).not.toBeInTheDocument();
  });

  it("requires the server to resolve the exact selected profile, even for a well-formed forgery", async () => {
    const forged = { ...locator, artifact_id: `sha256:${"9".repeat(64)}` };
    const selected = new URLSearchParams({
      policyBranch: forged.artifact_id,
      policyBranchProfile: forged.manifest_profile_sha256,
    });
    read.mockRejectedValueOnce(
      new RuntimeApiRequestError(null, 404, "Not found"),
    );
    renderFailure(`/runs/${runId}/overview?${selected}`);
    expect(
      await screen.findByText(/This saved candidate is unavailable/),
    ).toBeVisible();
    expect(read).toHaveBeenCalledExactlyOnceWith(runId, forged);
    expect(
      screen.queryByTestId("protected-policy-branch"),
    ).not.toBeInTheDocument();
  });

  it.each([
    [`/runs/${runId}/overview?${search}&surface=other`, 403],
    [
      `/runs/${runId}/overview?${search}&policyBranch=${encodeURIComponent(locator.artifact_id)}`,
      403,
    ],
    [
      `/runs/${runId}/overview?policyBranch=sha256:forged&policyBranchProfile=${encodeURIComponent(locator.manifest_profile_sha256)}`,
      403,
    ],
    [`/runs/${runId}/overview?${search}`, 500],
  ])(
    "keeps unrelated, ambiguous, malformed or non-403 routes denied",
    async (entry, status) => {
      renderFailure(entry, status);
      expect(
        await screen.findByText(
          /Unavailable|This screen hit an unexpected error/,
        ),
      ).toBeVisible();
      expect(read).not.toHaveBeenCalled();
      expect(
        screen.queryByTestId("protected-policy-branch"),
      ).not.toBeInTheDocument();
    },
  );

  it("does not call the branch route without current reader permission", async () => {
    identity.canView = false;
    renderFailure(`/runs/${runId}/overview?${search}`);
    expect(
      await screen.findByText(/This saved candidate is unavailable/),
    ).toBeVisible();
    expect(read).not.toHaveBeenCalled();
  });

  it("respects the runs workspace feature flag", async () => {
    identity.workspaceEnabled = false;
    renderFailure(`/runs/${runId}/overview?${search}`);
    expect(
      await screen.findByText(/This saved candidate is unavailable/),
    ).toBeVisible();
    expect(read).not.toHaveBeenCalled();
  });
});

describe("protected policy edition route fallback", () => {
  beforeEach(() => {
    identity.canView = true;
    identity.workspaceEnabled = true;
    readEdition.mockReset().mockResolvedValue(initialPolicyRevision);
  });

  it("displays the authorized edition after a broad read refusal and disables edit", async () => {
    renderFailure(`/runs/${runId}/overview?policyRevision=1`);
    const editor = await screen.findByTestId("policy-revision-editor");
    expect(readEdition).toHaveBeenCalledExactlyOnceWith(runId, 1);
    expect(
      within(editor).getByRole("button", { name: "Review change" }),
    ).toBeDisabled();
    expect(screen.queryByText("Broad run content")).not.toBeInTheDocument();
  });

  it("keeps the exact edition unavailable when the authorized reader gets a refusal", async () => {
    readEdition.mockResolvedValueOnce(null);
    renderFailure(`/runs/${runId}/overview?policyRevision=1`);
    expect(
      await screen.findByText(/The selected edition could not be opened/i),
    ).toBeVisible();
    expect(
      screen.queryByTestId("policy-revision-editor"),
    ).not.toBeInTheDocument();
  });

  it("preserves the refusal for an ambiguous selection", async () => {
    renderFailure(`/runs/${runId}/overview?policyRevision=1&policyRevision=2`);
    expect(await screen.findByText("Unavailable")).toBeVisible();
    expect(readEdition).not.toHaveBeenCalled();
  });
});
