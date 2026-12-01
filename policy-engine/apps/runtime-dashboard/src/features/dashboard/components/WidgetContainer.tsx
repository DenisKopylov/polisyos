import type { ReactNode } from "react";
import type {
  DraggableAttributes,
  DraggableSyntheticListeners,
} from "@dnd-kit/core";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";

type WidgetContainerProps = {
  title: string;
  isEditing: boolean;
  isDragging: boolean;
  dragHandleAttributes?: DraggableAttributes;
  dragHandleListeners?: DraggableSyntheticListeners;
  setDragHandleNodeRef?: (element: HTMLElement | null) => void;
  onHide: () => void;
  children: ReactNode;
};

export function WidgetContainer({
  title,
  isEditing,
  isDragging,
  dragHandleAttributes,
  dragHandleListeners,
  setDragHandleNodeRef,
  onHide,
  children,
}: WidgetContainerProps) {
  const { t } = useI18n();
  return (
    <section
      aria-label={title}
      className={cn(
        "relative rounded-2xl",
        isDragging && "z-10 shadow-lg ring-2 ring-[var(--chart-primary)]",
        isEditing && "ring-dashed ring-1 ring-[var(--chart-neutral)]",
      )}
    >
      {isEditing && (
        <div className="flex items-center justify-between gap-2 px-3 py-2">
          <button
            type="button"
            ref={setDragHandleNodeRef}
            {...dragHandleAttributes}
            {...dragHandleListeners}
            className="text-muted cursor-grab active:cursor-grabbing"
            aria-label={`${t("features.dashboard.widgets.dragToReorder")} ${title}`}
          >
            {"\u2630"}
          </button>
          <button
            type="button"
            onClick={onHide}
            className="text-muted hover:text-[var(--chart-alert)]"
            aria-label={`Hide ${title} widget`}
          >
            {"\u2715"}
          </button>
        </div>
      )}
      {children}
    </section>
  );
}
