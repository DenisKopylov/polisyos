import { act, fireEvent, render, screen, within } from "@testing-library/react";

import { LiveAnnouncerProvider } from "@/shared/a11y";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { ToastProvider, useToast } from "./ToastProvider";

function ToastProbe() {
  const { pushToast } = useToast();

  return (
    <div>
      <button
        type="button"
        onClick={() =>
          pushToast({
            title: "Access denied",
            description: "The runtime rejected this request.",
            tone: "error",
          })
        }
      >
        Show error toast
      </button>
      <button
        type="button"
        onClick={() =>
          pushToast({
            title: "Background sync complete",
            description: "The run list is up to date.",
            tone: "info",
          })
        }
      >
        Show info toast
      </button>
    </div>
  );
}

describe("ToastProvider", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps urgent and ordinary toast announcements in one channel per priority", async () => {
    render(
      <LocaleProvider>
        <LiveAnnouncerProvider>
          <ToastProvider>
            <ToastProbe />
          </ToastProvider>
        </LiveAnnouncerProvider>
      </LocaleProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Show error toast" }));
    fireEvent.click(screen.getByRole("button", { name: "Show info toast" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });

    const alert = screen.getByRole("alert");
    const status = screen.getByRole("status");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getAllByRole("status")).toHaveLength(1);
    expect(alert).toHaveTextContent(
      "Access denied. The runtime rejected this request.",
    );
    expect(status).toHaveTextContent(
      "Background sync complete. The run list is up to date.",
    );

    const notifications = screen.getByRole("region", { name: "Notifications" });
    expect(
      within(notifications).getByText("Access denied"),
    ).toBeInTheDocument();
    expect(
      within(notifications).getByText("The runtime rejected this request."),
    ).toBeInTheDocument();
    expect(
      within(notifications).getByText("Background sync complete"),
    ).toBeInTheDocument();
    expect(
      within(notifications).getByText("The run list is up to date."),
    ).toBeInTheDocument();
    expect(
      within(notifications).getAllByRole("button", { name: "Close" }),
    ).toHaveLength(2);
  });
});
