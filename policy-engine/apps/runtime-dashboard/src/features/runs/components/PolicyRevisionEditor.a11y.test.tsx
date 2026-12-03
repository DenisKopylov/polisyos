import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import en from "@/shared/i18n/locales/en.json";
import uk from "@/shared/i18n/locales/uk.json";
import { initialPolicyRevision } from "@/test/fixtures/policyRevision";

const api = vi.hoisted(() => ({
  read: vi.fn(),
  preview: vi.fn(),
  confirm: vi.fn(),
}));

vi.mock("../api/policyRevision", () => ({
  readPolicyRevision: api.read,
  previewPolicyRevision: api.preview,
  confirmPolicyRevision: api.confirm,
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => ({
    decision: { kind: "verified", can: () => true },
    sessionGeneration: "accessibility-test-session",
  }),
}));

import { PolicyRevisionEditor } from "./PolicyRevisionEditor";

const historical = {
  ...initialPolicyRevision,
  current_edition: 2,
  can_edit: false,
};
const runId = historical.document.run_id;

function CurrentLocation() {
  const location = useLocation();
  return (
    <output data-testid="current-location">
      {location.pathname}
      {location.search}
    </output>
  );
}

afterEach(() => {
  window.localStorage.clear();
  api.read.mockReset();
});

describe("Policy revision accessibility", () => {
  it.each([
    ["en", en.policyRevision],
    ["uk", uk.policyRevision],
  ] as const)(
    "connects the historical restriction to the action in %s",
    async (locale, copy) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      api.read.mockResolvedValue(historical);
      const user = userEvent.setup();
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={[`/runs/${runId}?policyRevision=1`]}>
            <LocaleProvider>
              <PolicyRevisionEditor runId={runId} />
              <CurrentLocation />
            </LocaleProvider>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const action = await screen.findByRole("button", { name: copy.review });
      expect(api.read).toHaveBeenCalledWith(runId, 1);
      expect(action).toBeDisabled();
      expect(action).toHaveAccessibleDescription(copy.historicalReadOnly);
      const descriptionId = action.getAttribute("aria-describedby");
      if (!descriptionId)
        throw new Error("The action is missing its status relationship.");
      const description = screen.getByText(copy.historicalReadOnly);
      expect(description).toHaveAttribute("id", descriptionId);
      expect(description).toBeVisible();
      expect(description).toHaveTextContent(copy.historicalReadOnly);

      // Remove only the semantic relationship while leaving the visible text and styling intact.
      const className = action.className;
      action.removeAttribute("aria-describedby");
      expect(description).toHaveTextContent(copy.historicalReadOnly);
      expect(action.className).toBe(className);
      expect(action).not.toHaveAccessibleDescription(copy.historicalReadOnly);
      action.setAttribute("aria-describedby", descriptionId);

      const currentLink = screen.getByRole("link", { name: copy.current });
      let reached = false;
      for (let step = 0; step < 12; step += 1) {
        await user.tab();
        if (currentLink.matches(":focus")) {
          reached = true;
          break;
        }
      }
      expect(reached).toBe(true);
      await user.keyboard("{Enter}");
      await waitFor(() =>
        expect(screen.getByTestId("current-location")).toHaveTextContent(
          `/runs/${runId}`,
        ),
      );
      expect(screen.getByTestId("current-location")).not.toHaveTextContent(
        "policyRevision=1",
      );
      client.clear();
    },
  );
});
