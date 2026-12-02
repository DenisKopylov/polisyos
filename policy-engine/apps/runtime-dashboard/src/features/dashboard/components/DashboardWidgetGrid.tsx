import type { ReactNode } from "react";
import { useCallback } from "react";
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
} from "@dnd-kit/core";
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  rectSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useStore } from "zustand";

import { useLiveAnnouncer } from "@/shared/a11y";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";

import {
  DASHBOARD_WIDGETS,
  type DashboardLayoutStore,
  type WidgetId,
} from "../state/useDashboardLayoutStore";
import { WidgetContainer } from "./WidgetContainer";

type DashboardWidgetGridProps = {
  panels: Record<WidgetId, ReactNode>;
  store: DashboardLayoutStore;
};

function SortableWidget({
  id,
  isEditing,
  onHide,
  canMoveEarlier,
  canMoveLater,
  onMoveEarlier,
  onMoveLater,
  children,
}: {
  id: WidgetId;
  isEditing: boolean;
  onHide: () => void;
  canMoveEarlier: boolean;
  canMoveLater: boolean;
  onMoveEarlier: () => void;
  onMoveLater: () => void;
  children: ReactNode;
}) {
  const { t } = useI18n();
  const {
    attributes,
    listeners,
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id });

  const { size, titleKey } = DASHBOARD_WIDGETS[id];

  return (
    <div
      ref={setNodeRef}
      className={cn(size === "lg" && "md:col-span-2")}
      style={{ transform: CSS.Transform.toString(transform), transition }}
    >
      <WidgetContainer
        title={t(titleKey)}
        isEditing={isEditing}
        isDragging={isDragging}
        dragHandleAttributes={attributes}
        dragHandleListeners={listeners}
        setDragHandleNodeRef={setActivatorNodeRef}
        onHide={onHide}
        canMoveEarlier={canMoveEarlier}
        canMoveLater={canMoveLater}
        onMoveEarlier={onMoveEarlier}
        onMoveLater={onMoveLater}
      >
        {children}
      </WidgetContainer>
    </div>
  );
}

export function DashboardWidgetGrid({
  panels,
  store,
}: DashboardWidgetGridProps) {
  const { widgets, isEditing, reorderWidget, toggleWidgetVisibility } =
    useStore(store);
  const { t } = useI18n();
  const { announce } = useLiveAnnouncer();
  const visibleWidgets = widgets.filter((widget) => widget.visible);
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 8 } }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    }),
  );

  const handleDragEnd = useCallback(
    ({ active, over }: DragEndEvent) => {
      if (over) reorderWidget(String(active.id), String(over.id));
    },
    [reorderWidget],
  );

  return (
    <DndContext
      sensors={sensors}
      collisionDetection={closestCenter}
      onDragEnd={handleDragEnd}
    >
      <SortableContext
        items={visibleWidgets.map(({ id }) => id)}
        strategy={rectSortingStrategy}
        disabled={!isEditing}
      >
        <div
          className="grid gap-5 md:grid-cols-2"
          data-testid="dashboard-widget-grid"
        >
          {visibleWidgets.map(({ id }, index) => {
            const previousWidget = visibleWidgets[index - 1];
            const nextWidget = visibleWidgets[index + 1];
            const title = t(DASHBOARD_WIDGETS[id].titleKey);

            return (
              <SortableWidget
                key={id}
                id={id}
                isEditing={isEditing}
                onHide={() => toggleWidgetVisibility(id)}
                canMoveEarlier={previousWidget !== undefined}
                canMoveLater={nextWidget !== undefined}
                onMoveEarlier={() => {
                  if (!previousWidget) return;
                  reorderWidget(id, previousWidget.id);
                  const position =
                    store
                      .getState()
                      .widgets.filter((widget) => widget.visible)
                      .findIndex((widget) => widget.id === id) + 1;
                  if (position !== index) return;
                  announce(
                    t("features.dashboard.widgets.movedEarlier", {
                      title,
                      position,
                    }),
                    "polite",
                  );
                }}
                onMoveLater={() => {
                  if (!nextWidget) return;
                  reorderWidget(id, nextWidget.id);
                  const position =
                    store
                      .getState()
                      .widgets.filter((widget) => widget.visible)
                      .findIndex((widget) => widget.id === id) + 1;
                  if (position !== index + 2) return;
                  announce(
                    t("features.dashboard.widgets.movedLater", {
                      title,
                      position,
                    }),
                    "polite",
                  );
                }}
              >
                {panels[id]}
              </SortableWidget>
            );
          })}
        </div>
      </SortableContext>
    </DndContext>
  );
}
