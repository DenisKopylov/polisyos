import { z } from "zod";
import { createStore } from "zustand";

import type { AuthorityLocalScope } from "@/app/offline/authorityLocalState";

const WIDGET_IDS = [
  "action-queue",
  "hero-metrics",
  "quick-insights",
  "status-chart",
  "duration-trend",
  "source-coverage",
  "promotions",
] as const;

export type WidgetId = (typeof WIDGET_IDS)[number];

export const DASHBOARD_WIDGETS = {
  "action-queue": { titleKey: "pages.dashboard.actionQueueTitle", size: "lg" },
  "hero-metrics": { titleKey: "pages.dashboard.indexFreshness", size: "lg" },
  "quick-insights": { titleKey: "pages.dashboard.narrativeTitle", size: "lg" },
  "status-chart": { titleKey: "pages.dashboard.statusChartTitle", size: "md" },
  "duration-trend": { titleKey: "pages.dashboard.trendTitle", size: "md" },
  "source-coverage": { titleKey: "pages.dashboard.coverageTitle", size: "md" },
  promotions: { titleKey: "pages.dashboard.promotionsTitle", size: "md" },
} as const satisfies Record<WidgetId, { titleKey: string; size: "md" | "lg" }>;

const widgetSchema = z
  .object({ id: z.enum(WIDGET_IDS), visible: z.boolean() })
  .strict();

const widgetsSchema = z
  .array(widgetSchema)
  .length(WIDGET_IDS.length)
  .refine(
    (widgets) =>
      new Set(widgets.map(({ id }) => id)).size === WIDGET_IDS.length,
  );

const savedViewSchema = z
  .object({
    id: z.string().min(1),
    label: z.string().trim().min(1),
    widgets: widgetsSchema,
  })
  .strict();

const layoutSchema = z
  .object({
    widgets: widgetsSchema,
    savedViews: z
      .array(savedViewSchema)
      .refine(
        (views) => new Set(views.map(({ id }) => id)).size === views.length,
      ),
  })
  .strict();

const persistedLayoutSchema = z
  .object({ version: z.literal(1), state: layoutSchema })
  .strict();

export type WidgetConfig = z.infer<typeof widgetSchema>;
type DashboardLayout = z.infer<typeof layoutSchema>;

const DEFAULT_WIDGETS = WIDGET_IDS.map((id) => ({ id, visible: true }));
const INITIAL_LAYOUT: DashboardLayout = {
  widgets: DEFAULT_WIDGETS,
  savedViews: [],
};
const STORAGE_KEY = "polisyos.runtime.dashboard-layout";

export function isDefaultDashboardLayout(widgets: readonly WidgetConfig[]) {
  return (
    widgets.length === WIDGET_IDS.length &&
    widgets.every(
      (widget, index) => widget.id === WIDGET_IDS[index] && widget.visible,
    )
  );
}

function readLayout(storageKey: string | null): DashboardLayout {
  if (!storageKey) return INITIAL_LAYOUT;
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (!raw) return INITIAL_LAYOUT;
    const result = persistedLayoutSchema.safeParse(JSON.parse(raw));
    return result.success ? result.data.state : INITIAL_LAYOUT;
  } catch {
    return INITIAL_LAYOUT;
  }
}

type DashboardLayoutState = DashboardLayout & {
  isEditing: boolean;
  setEditing: (isEditing: boolean) => void;
  reorderWidget: (activeId: string, overId: string) => void;
  toggleWidgetVisibility: (id: WidgetId) => void;
  resetToDefault: () => void;
  saveView: (label: string) => boolean;
  loadView: (viewId: string) => void;
  deleteView: (viewId: string) => void;
};

export function createDashboardLayoutStore(scope: AuthorityLocalScope | null) {
  const storageKey =
    scope?.tenantId.trim() && scope.userId.trim()
      ? [STORAGE_KEY, scope.tenantId, scope.userId]
          .map(encodeURIComponent)
          .join(":")
      : null;

  return createStore<DashboardLayoutState>()((set, get) => {
    function updateLayout(next: DashboardLayout) {
      if (!storageKey) return false;
      try {
        window.localStorage.setItem(
          storageKey,
          JSON.stringify({ version: 1, state: next }),
        );
      } catch {
        return false;
      }
      set(next);
      return true;
    }

    return {
      ...readLayout(storageKey),
      isEditing: false,
      setEditing: (isEditing) => {
        if (storageKey) set({ isEditing });
      },
      reorderWidget: (activeId, overId) => {
        const { widgets, savedViews, isEditing } = get();
        if (!isEditing || activeId === overId) return;
        const from = widgets.findIndex(
          (widget) => widget.id === activeId && widget.visible,
        );
        const to = widgets.findIndex(
          (widget) => widget.id === overId && widget.visible,
        );
        const moved = widgets[from];
        if (!moved || to < 0) return;

        const orderedWidgets = [...widgets];
        orderedWidgets.splice(from, 1);
        orderedWidgets.splice(to, 0, moved);
        updateLayout({ widgets: orderedWidgets, savedViews });
      },
      toggleWidgetVisibility: (id) => {
        const { widgets, savedViews, isEditing } = get();
        if (!isEditing) return;
        updateLayout({
          widgets: widgets.map((widget) =>
            widget.id === id ? { ...widget, visible: !widget.visible } : widget,
          ),
          savedViews,
        });
      },
      resetToDefault: () => {
        updateLayout({
          widgets: DEFAULT_WIDGETS,
          savedViews: get().savedViews,
        });
      },
      saveView: (label) => {
        const name = label.trim();
        if (!name) return false;

        const { savedViews, widgets } = get();
        return updateLayout({
          widgets,
          savedViews: [
            ...savedViews,
            { id: crypto.randomUUID(), label: name, widgets },
          ],
        });
      },
      loadView: (id) => {
        const { savedViews } = get();
        const view = savedViews.find((candidate) => candidate.id === id);
        if (view) updateLayout({ widgets: view.widgets, savedViews });
      },
      deleteView: (id) => {
        const { savedViews, widgets } = get();
        updateLayout({
          widgets,
          savedViews: savedViews.filter((view) => view.id !== id),
        });
      },
    };
  });
}

export type DashboardLayoutStore = ReturnType<
  typeof createDashboardLayoutStore
>;
