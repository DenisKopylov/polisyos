import { screen, within } from "@testing-library/react";

import { RuntimeApiRequestError } from "@/api/http";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { NetworkStatusProvider } from "@/shared/network";
import { renderWithProviders } from "@/test/render";

import { ApiErrorAlert } from "./ApiErrorAlert";

const cases = [
  {
    status: 0,
    en: [
      "Connection is unavailable.",
      "Reconnect, then check the current state",
    ],
    uk: [
      "З’єднання недоступне.",
      "Відновіть з’єднання й перевірте поточний стан",
    ],
  },
  {
    status: 403,
    en: [
      "This request needs different access.",
      "Check your sign-in and permissions",
    ],
    uk: [
      "Для цього запиту потрібен інший рівень доступу.",
      "Перевірте вхід і дозволи",
    ],
  },
  {
    status: 404,
    en: ["The requested item was not found.", "Check the link or identifier"],
    uk: [
      "Запитаний об’єкт не знайдено.",
      "Перевірте посилання або ідентифікатор",
    ],
  },
  {
    status: 409,
    en: [
      "The request conflicts with the current state.",
      "Refresh the current state",
    ],
    uk: ["Запит суперечить поточному стану.", "Оновіть поточний стан"],
  },
  {
    status: 422,
    en: ["The service reported an input problem.", "Review the entered values"],
    uk: [
      "Сервіс повідомив про проблему з вхідними даними.",
      "Перевірте введені значення",
    ],
  },
  {
    status: 503,
    en: [
      "The service reported a server problem.",
      "Wait briefly and check the current state",
    ],
    uk: [
      "Сервіс повідомив про збій сервера.",
      "Зачекайте трохи й перевірте поточний стан",
    ],
  },
  {
    status: 418,
    en: [
      "The request result is not established here.",
      "Check the current state",
    ],
    uk: ["Результат запиту тут не встановлено.", "Перевірте поточний стан"],
  },
] as const;

afterEach(() => {
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  vi.restoreAllMocks();
});

describe("ApiErrorAlert", () => {
  it.each(cases)(
    "explains status $status and its next step in both product locales",
    ({ status, en, uk }) => {
      for (const [locale, expected] of [
        ["en", en],
        ["uk", uk],
      ] as const) {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
        const view = renderWithProviders(
          <ApiErrorAlert
            error={
              new RuntimeApiRequestError(null, status, "internal diagnostic")
            }
          />,
        );
        expect(screen.getByText(expected[0])).toBeInTheDocument();
        expect(screen.getByText(new RegExp(expected[1]))).toBeInTheDocument();
        expect(
          screen.getByText(
            locale === "en" ? "Technical details" : "Технічні відомості",
          ),
        ).toBeInTheDocument();
        const details = screen.getByTestId("api-error-technical-details");
        expect(details).not.toHaveAttribute("open");
        expect(
          within(details).getByText("internal diagnostic"),
        ).toBeInTheDocument();
        view.unmount();
      }
    },
  );

  it.each([401, 400])(
    "keeps status %i in the access or input family",
    (status) => {
      const expected =
        status === 401
          ? "This request needs different access."
          : "The service reported an input problem.";
      renderWithProviders(
        <ApiErrorAlert
          error={new RuntimeApiRequestError(null, status, "raw")}
        />,
      );
      expect(screen.getByText(expected)).toBeInTheDocument();
    },
  );

  it.each([
    {
      locale: "en",
      title: "Action outcome not confirmed",
      uncertainty: /Whether the action took effect is still unknown/,
      technicalLabel: "Technical details",
    },
    {
      locale: "uk",
      title: "Результат дії не підтверджено",
      uncertainty: /Поки невідомо, чи виконано дію/,
      technicalLabel: "Технічні відомості",
    },
  ])(
    "keeps an uncertain mutation undecided in $locale",
    ({ locale, title, uncertainty, technicalLabel }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      renderWithProviders(
        <ApiErrorAlert
          error={new Error("response lost after persistence")}
          mutationOutcome="unconfirmed"
        />,
      );

      expect(screen.getByText(title)).toBeInTheDocument();
      expect(screen.getByText(uncertainty)).toBeInTheDocument();
      expect(screen.getByText(technicalLabel)).toBeInTheDocument();
      const details = screen.getByTestId("api-error-technical-details");
      expect(details).not.toHaveAttribute("open");
      expect(
        within(details).getByText("response lost after persistence"),
      ).toBeInTheDocument();
    },
  );

  it("uses the observed offline state for a fetch error without an HTTP response", () => {
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
    renderWithProviders(
      <NetworkStatusProvider>
        <ApiErrorAlert error={new TypeError("Failed to fetch")} />
      </NetworkStatusProvider>,
    );

    expect(screen.getByText("Connection is unavailable.")).toBeInTheDocument();
    expect(
      screen.queryByText("The request result is not established here."),
    ).not.toBeInTheDocument();
  });

  it("keeps request identifiers and server detail inside technical details", () => {
    const error = new RuntimeApiRequestError(
      {
        code: "runtime_failed",
        detail: "Runtime queue unavailable",
        error: null,
        instance: null,
        request_id: "req-123",
        status: 503,
        status_code: 503,
        title: "Runtime API error",
        type: "about:blank",
      },
      503,
      "Fallback message",
    );
    renderWithProviders(<ApiErrorAlert error={error} title="Custom title" />);

    expect(screen.getByText("Custom title")).toBeInTheDocument();
    expect(screen.getByText("Technical details")).toBeInTheDocument();
    const details = screen.getByTestId("api-error-technical-details");
    expect(details).not.toHaveAttribute("open");
    expect(
      within(details).getByText("Runtime queue unavailable"),
    ).toBeInTheDocument();
    expect(within(details).getByText("status=503")).toBeInTheDocument();
    expect(
      within(details).getByText("code=runtime_failed"),
    ).toBeInTheDocument();
    expect(within(details).getByText("request_id=req-123")).toBeInTheDocument();
  });
});
