import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";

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
});
