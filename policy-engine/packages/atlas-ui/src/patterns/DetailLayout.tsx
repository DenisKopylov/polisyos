import type { ReactNode } from "react";

import { cn } from "../lib/cn";

export type DetailLayoutProps = {
  header?: ReactNode;
  sidebar?: ReactNode;
  content: ReactNode;
  footer?: ReactNode;
  className?: string;
};

export function DetailLayout({
  className,
  content,
  footer,
  header,
  sidebar,
}: DetailLayoutProps) {
  return (
    <div className={cn("min-w-0 space-y-5", className)}>
      {header}
      <div
        className={cn(
          "grid min-w-0 grid-cols-1 gap-5",
          sidebar && "xl:grid-cols-[280px_minmax(0,1fr)]",
        )}
      >
        {sidebar ? <div className="min-w-0">{sidebar}</div> : null}
        <div className="min-w-0">{content}</div>
      </div>
      {footer}
    </div>
  );
}
