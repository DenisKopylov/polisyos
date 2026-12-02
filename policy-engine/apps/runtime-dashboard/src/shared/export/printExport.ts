/**
 * Print and PDF export utility.
 *
 * Provides two strategies:
 * 1. Browser print dialog (window.print) with print-optimized CSS
 * 2. Client-side PDF generation using the browser's print-to-PDF capability
 *
 * For more advanced PDF generation (custom headers, charts as images),
 * a future iteration can integrate jspdf + html2canvas.
 */

import { formatDate } from "@/shared/lib/utils";
import { trackExportTriggered } from "@/shared/telemetry/extendedEvents";

export type PrintOptions = {
  /** Title for the printed document. */
  title?: string;
  /** CSS selector for the content to print. If omitted, prints the full page. */
  contentSelector?: string;
  /** Whether to include a timestamp in the header. */
  includeTimestamp?: boolean;
  /** Callback before print (e.g., expand collapsed sections). */
  onBeforePrint?: () => void;
  /** Callback after print. */
  onAfterPrint?: () => void;
};

/**
 * Trigger the browser's print dialog with print-optimized styles.
 *
 * The CSS @media print rules in styles.css handle layout cleanup:
 * - Hides sidebar, nav, actions
 * - Removes borders, shadows, backgrounds
 * - Shows link URLs inline
 */
export function triggerPrint(options?: PrintOptions): void {
  trackExportTriggered("pdf");

  const originalTitle = document.title;
  const meta = options?.includeTimestamp
    ? document.createElement("meta")
    : null;
  const hidden: {
    element: HTMLElement | SVGElement;
    display: string;
    priority: string;
    hadStyle: boolean;
  }[] = [];

  try {
    if (options?.title) {
      document.title = options.title;
    }

    if (meta) {
      meta.name = "print-timestamp";
      meta.content = formatDate(Date.now());
      document.head.appendChild(meta);
    }

    options?.onBeforePrint?.();

    const content = options?.contentSelector
      ? document.querySelector(options.contentSelector)
      : null;
    if (content && document.body.contains(content)) {
      // Keep the selected subtree and its ancestors in the existing print layout.
      for (
        let branch: Element | null = content;
        branch && branch !== document.body;
        branch = branch.parentElement
      ) {
        for (const sibling of branch.parentElement?.children ?? []) {
          if (
            sibling === branch ||
            !(sibling instanceof HTMLElement || sibling instanceof SVGElement)
          ) {
            continue;
          }
          hidden.push({
            element: sibling,
            display: sibling.style.getPropertyValue("display"),
            priority: sibling.style.getPropertyPriority("display"),
            hadStyle: sibling.hasAttribute("style"),
          });
          sibling.style.setProperty("display", "none", "important");
        }
      }
    }

    window.print();
  } finally {
    for (const { element, display, priority, hadStyle } of hidden) {
      element.style.setProperty("display", display, priority);
      if (!hadStyle && element.style.length === 0) {
        element.removeAttribute("style");
      }
    }
    meta?.remove();
    if (options?.title) {
      document.title = originalTitle;
    }
    options?.onAfterPrint?.();
  }
}

/**
 * Export a DOM element's content as a downloadable PNG screenshot.
 *
 * Uses the Canvas API to render HTML content.
 * For complex layouts, html2canvas can be added as a dependency.
 */
export function exportElementAsImage(
  element: HTMLElement,
  filename = "export.png",
): Promise<void> {
  trackExportTriggered("png");

  const { width, height } = element.getBoundingClientRect();
  if (width <= 0 || height <= 0) {
    return Promise.reject(new Error("Cannot export an element with zero size"));
  }

  const clone = element.cloneNode(true) as HTMLElement;
  const pixelRatio =
    typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;

  const svg = `
    <svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">
      <foreignObject width="100%" height="100%">
        <div
          xmlns="http://www.w3.org/1999/xhtml"
          style="width:${width}px;height:${height}px;overflow:hidden;"
        >
          ${clone.outerHTML}
        </div>
      </foreignObject>
    </svg>
  `;

  const svgBlob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
  const svgUrl = URL.createObjectURL(svgBlob);

  const image = new Image();
  image.decoding = "async";

  const canvas = document.createElement("canvas");
  canvas.width = Math.ceil(width * pixelRatio);
  canvas.height = Math.ceil(height * pixelRatio);
  const context = canvas.getContext("2d");
  if (!context) {
    URL.revokeObjectURL(svgUrl);
    return Promise.reject(new Error("Canvas 2D context is unavailable"));
  }

  context.scale(pixelRatio, pixelRatio);

  return new Promise<void>((resolve, reject) => {
    image.onload = () => {
      try {
        context.clearRect(0, 0, width, height);
        context.drawImage(image, 0, 0, width, height);
        canvas.toBlob((blob) => {
          URL.revokeObjectURL(svgUrl);
          if (!blob) {
            reject(new Error("PNG rasterization failed"));
            return;
          }

          const pngUrl = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.download = filename;
          link.href = pngUrl;
          link.click();
          URL.revokeObjectURL(pngUrl);
          resolve();
        }, "image/png");
      } catch (error) {
        URL.revokeObjectURL(svgUrl);
        reject(
          error instanceof Error
            ? error
            : new Error("PNG export failed while drawing the canvas"),
        );
      }
    };
    image.onerror = () => {
      URL.revokeObjectURL(svgUrl);
      reject(new Error("PNG rasterization failed"));
    };
    image.src = svgUrl;
  });
}
