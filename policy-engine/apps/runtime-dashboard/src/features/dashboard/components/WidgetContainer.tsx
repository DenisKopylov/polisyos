import type { ReactNode } from "react";
import type {
  DraggableAttributes,
  DraggableSyntheticListeners,
} from "@dnd-kit/core";
import { ArrowDown, ArrowUp } from "lucide-react";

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
  canMoveEarlier: boolean;
  canMoveLater: boolean;
  onMoveEarlier: () => void;
  onMoveLater: () => void;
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
  canMoveEarlier,
  canMoveLater,
  onMoveEarlier,
  onMoveLater,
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
          <div className="flex items-center gap-1">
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
              aria-label={t("features.dashboard.widgets.moveEarlier", {
                title,
              })}
              aria-disabled={!canMoveEarlier}
              className="text-muted min-h-11 min-w-11 rounded-md aria-disabled:opacity-50"
              onClick={onMoveEarlier}
            >
              <ArrowUp aria-hidden="true" className="mx-auto size-4" />
            </button>
            <button
              type="button"
              aria-label={t("features.dashboard.widgets.moveLater", {
                title,
              })}
              aria-disabled={!canMoveLater}
              className="text-muted min-h-11 min-w-11 rounded-md aria-disabled:opacity-50"
              onClick={onMoveLater}
            >
              <ArrowDown aria-hidden="true" className="mx-auto size-4" />
            </button>
          </div>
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
