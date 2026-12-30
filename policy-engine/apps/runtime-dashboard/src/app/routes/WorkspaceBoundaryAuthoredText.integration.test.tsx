import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach } from "vitest";

import {
  AuthoredText,
  AuthorshipProvider,
  AuthorshipTimeline,
} from "@/shared/ui/authored-text";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { WorkspaceBoundary } from "./WorkspaceBoundary";

const CITATION_SOURCE = "Evidence bundle EB-17";
const CITATION_HREF = "/evidence?focus=artifact&artifactId=eb_17&runId=run-42";

afterEach(() => {
  window.history.replaceState(null, "", "/");
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
});

describe("WorkspaceBoundary authorship", () => {
  it.each([
    {
      locale: "en",
      intlLocale: "en-US",
      title: "Authorship timeline",
      show: "Show authorship history",
      hide: "Hide authorship history",
    },
    {
      locale: "uk",
      intlLocale: "uk-UA",
      title: "Історія авторства",
      show: "Показати історію авторства",
      hide: "Приховати історію авторства",
    },
  ])(
    "opens and closes one $locale timeline by keyboard after workspace access is verified",
    async ({ locale, intlLocale, title, show, hide }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const user = userEvent.setup();
      const operatorTime = "2026-04-22T10:30:00Z";
      const draftTime = "2026-04-22T10:31:00Z";
      const citationTime = "2026-04-22T10:32:00Z";
      const operatorHref = "/runs/run-42/case#operator-note";
      const draftHref = "/runs/run-42/report#candidate-draft";
      const authRequested = vi.fn();
      let finishAuthRead!: () => void;
      const currentAuth = new Promise<void>((resolve) => {
        finishAuthRead = resolve;
      });
      server.use(
        http.get("*/api/v1/auth/me", async () => {
          authRequested();
          await currentAuth;
          return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
        }),
      );

      renderWithProviders(
        <WorkspaceBoundary workspaceKey="runsDecisions">
          <AuthorshipProvider highlightMode="prominent">
            <AuthoredText
              author="citation"
              sourceHref={CITATION_HREF}
              sourceRef={CITATION_SOURCE}
              timestamp={citationTime}
            >
              The baseline threshold is in section 12.
            </AuthoredText>
            <AuthoredText
              author="human"
              sourceHref={operatorHref}
              timestamp={operatorTime}
            >
              The operator recorded an implementation window.
            </AuthoredText>
            <AuthoredText
              author="drafter"
              reviewedByHuman
              sourceHref={draftHref}
              timestamp={draftTime}
            >
              The draft describes the policy trade-off.
            </AuthoredText>
            <AuthorshipTimeline />
          </AuthorshipProvider>
        </WorkspaceBoundary>,
        { initialEntries: ["/runs/run-42/overview"] },
      );

      try {
        await waitFor(() => expect(authRequested).toHaveBeenCalled());
        expect(
          screen.queryByRole("complementary", { name: title }),
        ).not.toBeInTheDocument();
      } finally {
        finishAuthRead();
      }

      const timeline = await screen.findByRole("complementary", {
        name: title,
      });
      const toggle = within(timeline).getByRole("button", { name: show });
      expect(toggle).toHaveAttribute("aria-expanded", "false");

      toggle.focus();
      await user.keyboard("{Enter}");
      expect(toggle).toHaveFocus();
      expect(toggle).toHaveAccessibleName(hide);
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      const list = within(timeline).getByRole("list");
      expect(list.parentElement?.id).toBe(toggle.getAttribute("aria-controls"));

      const links = within(list).getAllByRole("link");
      expect(links.map((link) => link.getAttribute("href"))).toEqual([
        operatorHref,
        draftHref,
        CITATION_HREF,
      ]);
      expect(links[1]).toHaveAttribute("data-authority-posture", "candidate");
      expect(links[1]).toHaveAttribute("data-review-attribution", "recorded");
      const formatter = new Intl.DateTimeFormat(intlLocale, {
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        month: "short",
        timeZoneName: "short",
        year: "numeric",
      });
      const times = within(list).getAllByRole("time");
      const instants = [operatorTime, draftTime, citationTime];
      expect(times.map((time) => time.getAttribute("datetime"))).toEqual(
        instants,
      );
      expect(times.map((time) => time.textContent)).toEqual(
        instants.map((instant) => formatter.format(new Date(instant))),
      );

      await user.tab();
      expect(links[0]).toHaveFocus();
      await user.keyboard("{Escape}");
      expect(toggle).toHaveFocus();
      expect(toggle).toHaveAccessibleName(show);
      expect(toggle).toHaveAttribute("aria-expanded", "false");
    },
  );
});
