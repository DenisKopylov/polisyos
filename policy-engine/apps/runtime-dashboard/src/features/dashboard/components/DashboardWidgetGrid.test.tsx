import type { ReactNode } from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { queryKeys } from "@/api/queryKeys";
import en from "@/shared/i18n/locales/en.json";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";

import {
  createDashboardLayoutStore,
  type DashboardLayoutStore,
  type WidgetId,
} from "../state/useDashboardLayoutStore";
import { DashboardToolbar } from "./DashboardToolbar";
import { DashboardWidgetGrid } from "./DashboardWidgetGrid";

const scope = { tenantId: "layout-tenant", userId: "layout-tester" };
const actionQueueTitle = en.pages.dashboard.actionQueueTitle;
const ANONYMOUS_KEY = "polisyos.runtime.dashboard-layout";
const STORAGE_KEY = `${ANONYMOUS_KEY}:${scope.tenantId}:${scope.userId}`;
const panels = {
  "action-queue": <p>Queue body</p>,
  "hero-metrics": <p>Metrics body</p>,
  "quick-insights": <p>Insights body</p>,
  "status-chart": <p>Status body</p>,
  "duration-trend": <p>Duration body</p>,
  "source-coverage": <p>Coverage body</p>,
  promotions: <p>Promotions body</p>,
} satisfies Record<WidgetId, ReactNode>;

async function renderDashboardWidgets(store: DashboardLayoutStore) {
  const rendered = renderWithProviders(
    <>
      <DashboardToolbar store={store} />
      <DashboardWidgetGrid panels={panels} store={store} />
    </>,
    { interactiveProviders: true },
  );
  await waitFor(() =>
    expect(
      rendered.queryClient.getQueryState(queryKeys.authMe())?.fetchStatus,
    ).toBe("idle"),
  );
  return rendered;
}

describe("DashboardWidgetGrid keyboard layout", () => {
  beforeEach(() => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  afterEach(() => {
    localStorage.removeItem(LOCALE_STORAGE_KEY);
    localStorage.removeItem(STORAGE_KEY);
    localStorage.removeItem(ANONYMOUS_KEY);
  });

  it("reorders, saves, and restores the layout with a fresh store", async () => {
    const user = userEvent.setup();
    const store = createDashboardLayoutStore(scope);
    const editor = await renderDashboardWidgets(store);
    await user.click(screen.getByRole("button", { name: "Customize" }));
    expect(store.getState().isEditing).toBe(true);
    expect(
      await screen.findByRole("button", { name: "Done editing" }),
    ).toBeVisible();
    const grid = screen.getByTestId("dashboard-widget-grid");

    // dnd-kit measures the sortable children; JSDOM has no layout boxes.
    // eslint-disable-next-line testing-library/no-node-access
    const items = Array.from(grid.children);
    expect(items).toHaveLength(7);
    const boxes = items.map((item) =>
      vi.spyOn(item, "getBoundingClientRect").mockImplementation(() => {
        // eslint-disable-next-line testing-library/no-node-access
        const index = Array.from(grid.children).indexOf(item);
        return new DOMRect(0, index * 100, 320, 80);
      }),
    );

    await user.tab();
    await user.tab();
    await user.tab();
    const first = within(grid).getByRole("button", {
      name: `Drag to reorder ${actionQueueTitle}`,
    });
    expect(first).toHaveFocus();
    await user.keyboard("[Space]");
    await waitFor(() => expect(first).toHaveAttribute("aria-pressed", "true"));
    await user.keyboard("{ArrowDown}[Space]");
    await waitFor(() =>
      expect(
        store
          .getState()
          .widgets.slice(0, 2)
          .map(({ id }) => id),
      ).toEqual(["hero-metrics", "action-queue"]),
    );
    boxes.forEach((box) => box.mockRestore());

    await user.click(screen.getByRole("button", { name: "Save view" }));
    await user.type(screen.getByPlaceholderText("View name"), "Keyboard order");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(
      screen.getByRole("button", {
        name: `Hide ${actionQueueTitle} widget`,
      }),
    );
    expect(screen.queryByText("Queue body")).not.toBeInTheDocument();

    editor.unmount();
    const reopened = createDashboardLayoutStore(scope);
    await renderDashboardWidgets(reopened);
    expect(screen.queryByText("Queue body")).not.toBeInTheDocument();
    expect(reopened.getState().widgets).toHaveLength(7);
    expect(reopened.getState().isEditing).toBe(false);
    await user.click(screen.getByRole("button", { name: "Views (1)" }));
    await user.click(screen.getByRole("button", { name: "Keyboard order" }));
    expect(screen.getByText("Queue body")).toBeVisible();
    expect(reopened.getState().widgets).toEqual(
      store.getState().savedViews[0]?.widgets,
    );
  });

  it("moves widgets with accessible controls and retains focus at the boundary", async () => {
    const user = userEvent.setup();
    const store = createDashboardLayoutStore(scope);
    const editor = await renderDashboardWidgets(store);
    await user.click(screen.getByRole("button", { name: "Customize" }));
    const grid = screen.getByTestId("dashboard-widget-grid");
    const order = () =>
      within(grid)
        .getAllByRole("region")
        .map((widget) => widget.getAttribute("aria-label"));
    const initialOrder = order();
    const initialVisibleIds = store
      .getState()
      .widgets.filter(({ visible }) => visible)
      .map(({ id }) => id);
    const moveEarlier = within(grid).getByRole("button", {
      name: `Move ${actionQueueTitle} earlier`,
    });
    const moveLater = within(grid).getByRole("button", {
      name: `Move ${actionQueueTitle} later`,
    });

    expect(moveEarlier).toHaveAttribute("aria-disabled", "true");
    expect(moveLater).toHaveAttribute("aria-disabled", "false");
    await user.click(moveEarlier);
    expect(order()).toEqual(initialOrder);
    expect(moveEarlier).toHaveFocus();

    const failedWrite = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementationOnce(() => {
        throw new DOMException("Full storage", "QuotaExceededError");
      });
    await user.click(moveLater);
    failedWrite.mockRestore();
    expect(order()).toEqual(initialOrder);
    await new Promise<void>((resolve) => {
      globalThis.setTimeout(resolve, 25);
    });
    expect(screen.getByTestId("live-announcer-polite")).toBeEmptyDOMElement();

    await user.click(moveLater);
    const expectedMovedIds = [
      initialVisibleIds[1],
      initialVisibleIds[0],
      ...initialVisibleIds.slice(2),
    ];
    await waitFor(() =>
      expect(order().slice(0, 2)).toEqual([initialOrder[1], initialOrder[0]]),
    );
    expect(moveLater).toHaveFocus();
    const reopenedAfterMove = createDashboardLayoutStore(scope);
    expect(
      reopenedAfterMove
        .getState()
        .widgets.filter(({ visible }) => visible)
        .map(({ id }) => id),
    ).toEqual(expectedMovedIds);
    await waitFor(() =>
      expect(screen.getByTestId("live-announcer-polite")).toHaveTextContent(
        `${actionQueueTitle} moved later to position 2`,
      ),
    );

    const movedEarlier = within(grid).getByRole("button", {
      name: `Move ${actionQueueTitle} earlier`,
    });
    movedEarlier.focus();
    await user.tab();
    await user.tab({ shift: true });
    await user.keyboard("{Enter}");
    await waitFor(() => expect(order()).toEqual(initialOrder));
    expect(movedEarlier).toHaveFocus();
    expect(movedEarlier).toHaveAttribute("aria-disabled", "true");
    await waitFor(() =>
      expect(screen.getByTestId("live-announcer-polite")).toHaveTextContent(
        `${actionQueueTitle} moved earlier to position 1`,
      ),
    );

    editor.unmount();
    const reopened = createDashboardLayoutStore(scope);
    expect(
      reopened
        .getState()
        .widgets.filter(({ visible }) => visible)
        .map(({ id }) => id),
    ).toEqual(initialVisibleIds);
  });

  it("withholds anonymous or malformed layouts and retains state when saving fails", () => {
    const store = createDashboardLayoutStore(scope);
    expect(store.getState().saveView("Not anonymous")).toBe(true);
    const saved = localStorage.getItem(STORAGE_KEY);
    expect(saved).not.toBeNull();

    localStorage.setItem(ANONYMOUS_KEY, saved!);
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ version: 1, state: { widgets: [], savedViews: [] } }),
    );
    const reopened = createDashboardLayoutStore(scope);
    expect(reopened.getState().widgets).toHaveLength(7);
    expect(reopened.getState().savedViews).toEqual([]);
    expect(createDashboardLayoutStore(null).getState().savedViews).toEqual([]);

    vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => {
      throw new DOMException("Full storage", "QuotaExceededError");
    });
    expect(store.getState().saveView("Storage failed")).toBe(false);
    expect(store.getState().savedViews.map(({ label }) => label)).toEqual([
      "Not anonymous",
    ]);
  });
});
