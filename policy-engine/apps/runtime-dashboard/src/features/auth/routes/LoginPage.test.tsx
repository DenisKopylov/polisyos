import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import ru from "@/shared/i18n/locales/ru.json";

import LoginPage from "@/features/auth/routes/LoginPage";

function renderLoginPage(
  initialEntry = "/login?next=%2Fruns%2Frun-1%2Foverview",
) {
  return render(
    <LocaleProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
        </Routes>
      </MemoryRouter>
    </LocaleProvider>,
  );
}

describe("LoginPage", () => {
  it("keeps Russian legacy session copy neutral about the failure cause", () => {
    expect(ru.pages.login.title).toBe("Войдите, чтобы продолжить");
    expect(ru.pages.login.body).toBe(
      "Не удалось подтвердить сессию runtime. Войдите, чтобы открыть нужную страницу.",
    );
  });

  it.each([
    ["en", "Sign in to continue", "Try opening the page again"],
    ["uk", "Увійдіть, щоб продовжити", "Відкрити сторінку ще раз"],
  ])(
    "describes the requested page without assuming a session expired in %s",
    async (locale, heading, action) => {
      const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      const lang = document.documentElement.lang;
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const user = userEvent.setup();
      const assignMock = vi.fn();
      const originalLocation = window.location;

      Object.defineProperty(window, "location", {
        configurable: true,
        value: { assign: assignMock } satisfies Partial<Location>,
      });

      try {
        renderLoginPage();

        expect(screen.getByTestId("login-page")).toBeInTheDocument();
        expect(screen.getByRole("heading", { name: heading })).toBeVisible();
        expect(screen.getByText(/\/runs\/run-1\/overview/)).toBeVisible();
        expect(screen.getByTestId("login-page")).not.toHaveTextContent(
          /401|expired|завершилась/i,
        );
        await user.click(screen.getByRole("button", { name: action }));
        expect(assignMock).toHaveBeenCalledWith("/runs/run-1/overview");
      } finally {
        if (stored === null) window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        else window.localStorage.setItem(LOCALE_STORAGE_KEY, stored);
        document.documentElement.lang = lang;
        Object.defineProperty(window, "location", {
          configurable: true,
          value: originalLocation,
        });
      }
    },
  );

  it.each([
    [
      "en",
      "runtime_unauthorized",
      "Sign in to continue",
      "We couldn't confirm your runtime session. Sign in to open the requested page.",
      "Try opening the page again",
    ],
    [
      "en",
      "auth_refresh_failed",
      "Sign in to continue",
      "We couldn't confirm your runtime session. Sign in to open the requested page.",
      "Try opening the page again",
    ],
    [
      "uk",
      "runtime_unauthorized",
      "Увійдіть, щоб продовжити",
      "Не вдалося підтвердити сесію runtime. Увійдіть, щоб відкрити потрібну сторінку.",
      "Відкрити сторінку ще раз",
    ],
    [
      "uk",
      "auth_refresh_failed",
      "Увійдіть, щоб продовжити",
      "Не вдалося підтвердити сесію runtime. Увійдіть, щоб відкрити потрібну сторінку.",
      "Відкрити сторінку ще раз",
    ],
  ] as const)(
    "shows cause-neutral session recovery for %s / %s and keeps the requested route",
    async (locale, reason, heading, message, action) => {
      const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      const lang = document.documentElement.lang;
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const user = userEvent.setup();
      const assignMock = vi.fn();
      const originalLocation = window.location;
      Object.defineProperty(window, "location", {
        configurable: true,
        value: { assign: assignMock } satisfies Partial<Location>,
      });

      try {
        const { unmount } = renderLoginPage(
          `/login?next=%2Fcompose&reason=${reason}`,
        );
        expect(screen.getByRole("heading", { name: heading })).toBeVisible();
        expect(screen.getByTestId("login-session-recovery")).toHaveAttribute(
          "role",
          "status",
        );
        expect(screen.getByTestId("login-session-recovery")).toHaveTextContent(
          message,
        );
        expect(
          screen.getByTestId("login-session-recovery"),
        ).not.toHaveTextContent(
          /401|unauthorized|expired|відмову в авторизації|завершилась/iu,
        );
        expect(screen.getByText(/\/compose/u)).toBeVisible();
        await user.click(screen.getByRole("button", { name: action }));
        expect(assignMock).toHaveBeenCalledWith("/compose");

        unmount();
        renderLoginPage("/login?next=%2Fcompose&reason=unrecognized");
        expect(
          screen.getByRole("heading", {
            name:
              locale === "en"
                ? "Sign in to continue"
                : "Увійдіть, щоб продовжити",
          }),
        ).toBeVisible();
        expect(screen.queryByTestId("login-session-recovery")).toBeNull();
      } finally {
        if (stored === null) window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        else window.localStorage.setItem(LOCALE_STORAGE_KEY, stored);
        document.documentElement.lang = lang;
        Object.defineProperty(window, "location", {
          configurable: true,
          value: originalLocation,
        });
      }
    },
  );
});
