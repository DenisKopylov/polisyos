import type { ReactNode } from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import type { WidgetConfig } from "@/features/dashboard/state/useDashboardLayoutStore";
import { useDashboardLayoutStore } from "@/features/dashboard/state/useDashboardLayoutStore";
import { renderWithProviders } from "@/test/render";

import { DashboardToolbar } from "./DashboardToolbar";
import { DashboardWidgetGrid } from "./DashboardWidgetGrid";

const STORAGE_KEY = "polisyos.runtime.dashboard-layout";

const WIDGET_RENDERERS: Record<string, (config: WidgetConfig) => ReactNode> = {
  action_queue: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
  duration_trend: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
  hero_metrics: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
  promotions: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
  quick_insights: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
  source_coverage: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
  status_chart: ({ id }) => <p data-testid={`widget-content-${id}`}>{id}</p>,
};

function widgetOrder(grid: HTMLElement) {
  return Array.from(grid.querySelectorAll("h4"), (heading) =>
    heading.textContent?.trim(),
  );
}

function sortableRect(index: number): DOMRect {
  const top = index * 100;
  return {
    x: 0,
    y: top,
    width: 320,
    height: 80,
    top,
    right: 320,
    bottom: top + 80,
    left: 0,
    toJSON: () => ({}),
  } as DOMRect;
}

function renderDashboardWidgets() {
  return renderWithProviders(
    <>
      <DashboardToolbar />
      <DashboardWidgetGrid renderers={WIDGET_RENDERERS} />
    </>,
    { interactiveProviders: true },
  );
}

describe("DashboardWidgetGrid keyboard layout", () => {
  beforeEach(() => {
    localStorage.setItem("polisyos.runtime.locale", "en");
    useDashboardLayoutStore.setState(
      useDashboardLayoutStore.getInitialState(),
      true,
    );
    useDashboardLayoutStore.persist.clearStorage();
  });

  afterEach(() => {
    useDashboardLayoutStore.setState(
      useDashboardLayoutStore.getInitialState(),
      true,
    );
    useDashboardLayoutStore.persist.clearStorage();
    localStorage.removeItem("polisyos.runtime.locale");
  });

  it("reorders by keyboard, restores the saved order, and hides without deleting", async () => {
    const user = userEvent.setup();
    const { container } = renderDashboardWidgets();
    // The unnamed grid needs direct layout access to install dnd-kit geometry in JSDOM.
    // eslint-disable-next-line testing-library/no-container, testing-library/no-node-access
    const grid = container.querySelector<HTMLElement>(
      ".grid.grid-cols-1.gap-4",
    );
    expect(grid).not.toBeNull();

    // dnd-kit measures direct sortable children; JSDOM does not provide layout boxes.
    // eslint-disable-next-line testing-library/no-node-access
    const sortableItems = Array.from(grid!.children) as HTMLElement[];
    expect(sortableItems).toHaveLength(7);
    const rectMocks = sortableItems.map((item) =>
      vi.spyOn(item, "getBoundingClientRect").mockImplementation(() =>
        // Keep the mocked box tied to the item's current sortable position.
        // eslint-disable-next-line testing-library/no-node-access
        sortableRect(Array.from(grid!.children).indexOf(item)),
      ),
    );

    const originalOrder = [
      "Key Metrics",
      "Action Queue",
      "Runs by Status",
      "Duration Trend",
      "Source Coverage",
      "Promotion Candidates",
      "Quick Insights",
    ];
    expect(widgetOrder(grid!)).toEqual(originalOrder);

    await user.click(screen.getByRole("button", { name: "Customize" }));
    await user.tab();
    await user.tab();
    await user.tab();

    const reorderHandles = screen.getAllByRole("button", {
      name: /^Drag to reorder/u,
    });
    expect(reorderHandles).toHaveLength(7);
    expect(reorderHandles[0]).toHaveFocus();

    await user.keyboard("[Space]");
    await waitFor(() => {
      expect(reorderHandles[0]).toHaveAttribute("aria-pressed", "true");
    });
    await user.keyboard("{ArrowDown}");
    await user.keyboard("[Space]");

    const reorderedOrder = [
      "Action Queue",
      "Key Metrics",
      ...originalOrder.slice(2),
    ];
    await waitFor(() => {
      expect(widgetOrder(grid!)).toEqual(reorderedOrder);
    });
    expect(
      useDashboardLayoutStore.getState().widgets.map(({ id }) => id),
    ).toEqual([
      "action-queue",
      "hero-metrics",
      "status-chart",
      "duration-trend",
      "source-coverage",
      "promotions",
      "quick-insights",
    ]);

    await user.click(screen.getByRole("button", { name: "Save view" }));
    await user.type(screen.getByPlaceholderText("View name"), "Keyboard order");
    await user.click(screen.getByRole("button", { name: /^Save$/u }));

    const persisted = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "{}") as {
      state?: { savedViews?: Array<{ widgets?: WidgetConfig[] }> };
    };
    expect(
      persisted.state?.savedViews?.[0]?.widgets?.map(({ id }) => id),
    ).toEqual([
      "action-queue",
      "hero-metrics",
      "status-chart",
      "duration-trend",
      "source-coverage",
      "promotions",
      "quick-insights",
    ]);

    act(() => {
      useDashboardLayoutStore.getState().resetToDefault();
    });
    expect(widgetOrder(grid!)).toEqual(originalOrder);
    await user.click(screen.getByRole("button", { name: "Views (1)" }));
    await user.click(screen.getByRole("button", { name: "Keyboard order" }));
    expect(widgetOrder(grid!)).toEqual(reorderedOrder);

    await user.click(
      screen.getByRole("button", { name: "Hide Action Queue widget" }),
    );
    expect(widgetOrder(grid!)).not.toContain("Action Queue");
    expect(useDashboardLayoutStore.getState().widgets).toHaveLength(7);
    expect(
      useDashboardLayoutStore
        .getState()
        .widgets.find(({ id }) => id === "action-queue"),
    ).toMatchObject({ visible: false });

    await user.click(screen.getByRole("button", { name: "+ Add widget (1)" }));
    expect(widgetOrder(grid!)).toEqual(reorderedOrder);
    expect(
      useDashboardLayoutStore
        .getState()
        .widgets.find(({ id }) => id === "action-queue"),
    ).toMatchObject({ visible: true });

    expect(within(grid!).getAllByTestId(/^widget-content-/u)).toHaveLength(7);
    rectMocks.forEach((mock) => mock.mockRestore());
  });
});
