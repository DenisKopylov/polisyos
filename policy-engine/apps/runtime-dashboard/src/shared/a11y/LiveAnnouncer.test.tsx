import { act, fireEvent, render, screen } from "@testing-library/react";

import { LiveAnnouncerProvider, useLiveAnnouncer } from "./LiveAnnouncer";

function AnnouncerProbe() {
  const { announce, clearAnnouncements } = useLiveAnnouncer();

  return (
    <div>
      <button
        type="button"
        onClick={() => {
          announce("Urgent decision required.", "assertive");
          announce("Background update received.", "polite");
        }}
      >
        Queue both priorities
      </button>
      <button
        type="button"
        onClick={() => {
          announce(
            "This notice is cleared before it is announced.",
            "assertive",
          );
          clearAnnouncements();
        }}
      >
        Clear pending notice
      </button>
    </div>
  );
}

describe("LiveAnnouncerProvider", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps urgent announcements when a polite update is queued before the timer", async () => {
    render(
      <LiveAnnouncerProvider>
        <AnnouncerProbe />
      </LiveAnnouncerProvider>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Queue both priorities" }),
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });

    expect(screen.getByTestId("live-announcer-assertive")).toHaveTextContent(
      "Urgent decision required.",
    );
    expect(screen.getByTestId("live-announcer-polite")).toHaveTextContent(
      "Background update received.",
    );
  });

  it("cancels pending announcements when cleared", async () => {
    render(
      <LiveAnnouncerProvider>
        <AnnouncerProbe />
      </LiveAnnouncerProvider>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Clear pending notice" }),
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });

    expect(
      screen.getByTestId("live-announcer-assertive"),
    ).toBeEmptyDOMElement();
    expect(screen.getByTestId("live-announcer-polite")).toBeEmptyDOMElement();
  });
});
