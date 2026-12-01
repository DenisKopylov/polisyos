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
  children,
}: {
  id: WidgetId;
  isEditing: boolean;
  onHide: () => void;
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
          {visibleWidgets.map(({ id }) => (
            <SortableWidget
              key={id}
              id={id}
              isEditing={isEditing}
              onHide={() => toggleWidgetVisibility(id)}
            >
              {panels[id]}
            </SortableWidget>
          ))}
        </div>
      </SortableContext>
    </DndContext>
  );
}
