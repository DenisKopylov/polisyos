import { act, fireEvent, render, screen, within } from "@testing-library/react";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";

import { ContrastEnforcer } from "./ContrastEnforcer";

vi.mock("@/shared/lib/a11yAudit", () => ({
  scheduleA11yAudit: vi.fn(),
}));

describe("ContrastEnforcer", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    window.__RUNTIME_DASHBOARD_TEST__ = false;
    vi.spyOn(HTMLElement.prototype, "getClientRects").mockImplementation(
      () => [{} as DOMRect] as unknown as DOMRectList,
    );
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.restoreAllMocks();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("discloses the checked scope and the findings omitted by the display cap", async () => {
    render(
      <LocaleProvider>
        <ContrastEnforcer />
        {Array.from({ length: 13 }, (_, index) => (
          <p
            id={`fg28-control-${index.toString().padStart(2, "0")}`}
            key={index}
            style={{
              backgroundColor: "rgb(255, 255, 255)",
              color: "rgb(255, 255, 255)",
            }}
          >
            Known contrast violation {index.toString().padStart(2, "0")}
          </p>
        ))}
      </LocaleProvider>,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(120);
    });

    const overlay = screen.getByRole("complementary");
    expect(overlay).toHaveTextContent(
      /Checked \d+ labeled elements? that passed this scan's layout and labeling filters/,
    );
    expect(overlay).toHaveTextContent("Contrast or exemption findings: 13");
    expect(overlay).toHaveTextContent("Showing 12 of 13; list truncated.");

    fireEvent.click(within(overlay).getByRole("button", { name: "Show" }));

    expect(within(overlay).getAllByRole("listitem")).toHaveLength(12);
    expect(within(overlay).getByText("#fg28-control-00")).toBeInTheDocument();
    expect(
      within(overlay).queryByText("#fg28-control-12"),
    ).not.toBeInTheDocument();
  });

  it("names the missing exemption attribute in its localized finding", async () => {
    render(
      <LocaleProvider>
        <ContrastEnforcer />
        <p data-a11y-exempt="true" id="fg28-exempt-control">
          Known exemption without a reason
        </p>
      </LocaleProvider>,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(120);
    });

    const overlay = screen.getByRole("complementary");
    fireEvent.click(within(overlay).getByRole("button", { name: "Show" }));

    expect(overlay).toHaveTextContent(
      "Missing data-a11y-exempt-reason justification.",
    );
  });

  it("shows a clean scan result with its measured scope", async () => {
    render(
      <LocaleProvider>
        <ContrastEnforcer />
        <p id="fg28-clean-control">Readable dark text</p>
      </LocaleProvider>,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(120);
    });

    expect(screen.getByRole("complementary")).toHaveTextContent(
      "No contrast or exemption findings",
    );
    expect(screen.getByRole("complementary")).toHaveTextContent(
      /Checked \d+ labeled elements? that passed this scan's layout and labeling filters/,
    );
  });
});
