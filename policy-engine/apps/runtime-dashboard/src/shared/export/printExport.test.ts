import { beforeEach, describe, expect, it, vi } from "vitest";

import { exportElementAsImage, triggerPrint } from "./printExport";

describe("triggerPrint", () => {
  it.each([false, true])(
    "isolates the selected subtree and restores the page when print throws: %s",
    (throws) => {
      const root = document.createElement("div");
      root.innerHTML = `
        <nav style="display: grid !important" data-print-hidden="true">Shell navigation</nav>
        <main>
          <header>Artifact Inspector metadata</header>
          <article id="print-selected">Selected causal report</article>
        </main>`;
      const outside = document.createElement("aside");
      document.body.append(root, outside);
      const nav = root.querySelector("nav")!;
      const header = root.querySelector("header")!;
      const target = root.querySelector("article")!;
      const originalTitle = document.title;
      const printError = new Error("print dialog failed");
      const afterPrint = vi.fn();
      const print = vi.spyOn(window, "print").mockImplementation(() => {
        for (const sibling of [nav, header, outside]) {
          expect(sibling.style.getPropertyValue("display")).toBe("none");
          expect(sibling.style.getPropertyPriority("display")).toBe(
            "important",
          );
        }
        expect(target.textContent).toBe("Selected causal report");
        expect(target.style.display).toBe("");
        expect(root.style.display).toBe("");
        expect(document.title).toBe("Selected causal report");
        expect(
          document.querySelector('meta[name="print-timestamp"]'),
        ).not.toBeNull();
        if (throws) throw printError;
      });

      try {
        const printSelected = () =>
          triggerPrint({
            contentSelector: "#print-selected",
            includeTimestamp: true,
            title: "Selected causal report",
            onAfterPrint: afterPrint,
          });
        const printFailures: unknown[] = [];
        try {
          printSelected();
        } catch (cause) {
          printFailures.push(cause);
        }
        expect(printFailures).toHaveLength(throws ? 1 : 0);
        expect(printFailures[0]).toBe(throws ? printError : undefined);

        expect(print).toHaveBeenCalledTimes(1);
        expect(nav.style.getPropertyValue("display")).toBe("grid");
        expect(nav.style.getPropertyPriority("display")).toBe("important");
        expect(nav.dataset.printHidden).toBe("true");
        expect(header.hasAttribute("style")).toBe(false);
        expect(outside.hasAttribute("style")).toBe(false);
        expect(document.title).toBe(originalTitle);
        expect(
          document.querySelector('meta[name="print-timestamp"]'),
        ).toBeNull();
        expect(afterPrint).toHaveBeenCalledTimes(1);
      } finally {
        print.mockRestore();
        for (const meta of document.querySelectorAll(
          'meta[name="print-timestamp"]',
        ))
          meta.remove();
        document.title = originalTitle;
        root.remove();
        outside.remove();
      }
    },
  );
});

describe("exportElementAsImage", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("rasterizes the element into a real PNG download", async () => {
    const element = document.createElement("div");
    element.textContent = "Export me";
    document.body.appendChild(element);

    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({
      bottom: 50,
      height: 50,
      left: 0,
      right: 120,
      top: 0,
      width: 120,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    } as DOMRect);

    const drawImage = vi.fn();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      clearRect: vi.fn(),
      drawImage,
      scale: vi.fn(),
    } as unknown as CanvasRenderingContext2D);
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(
      (callback) => {
        callback(new Blob(["png"], { type: "image/png" }));
      },
    );

    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    vi.spyOn(URL, "createObjectURL")
      .mockReturnValueOnce("blob:svg")
      .mockReturnValueOnce("blob:png");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);

    const originalImage = globalThis.Image;
    class MockImage {
      decoding = "async";
      onerror: null | (() => void) = null;
      onload: null | (() => void) = null;

      set src(_value: string) {
        this.onload?.();
      }
    }
    globalThis.Image = MockImage as unknown as typeof Image;

    try {
      await exportElementAsImage(element, "snapshot.png");

      expect(drawImage).toHaveBeenCalled();
      expect(clickSpy).toHaveBeenCalledTimes(1);
    } finally {
      globalThis.Image = originalImage;
      element.remove();
    }
  });

  it("inherits epoch semantics from the source DOM instead of reconstructing them", async () => {
    const element = document.createElement("div");
    element.dataset.renderRoot = "decision-bearing";
    element.innerHTML =
      '<span data-epoch-status="stale">Epoch epoch-17 · stale</span>';
    document.body.appendChild(element);

    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({
      bottom: 50,
      height: 50,
      left: 0,
      right: 120,
      top: 0,
      width: 120,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    } as DOMRect);
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      clearRect: vi.fn(),
      drawImage: vi.fn(),
      scale: vi.fn(),
    } as unknown as CanvasRenderingContext2D);
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(
      (callback) => {
        callback(new Blob(["png"], { type: "image/png" }));
      },
    );
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      () => undefined,
    );

    const rasterInputs: Blob[] = [];
    vi.spyOn(URL, "createObjectURL").mockImplementation((value) => {
      if (
        value instanceof Blob &&
        value.type === "image/svg+xml;charset=utf-8"
      ) {
        rasterInputs.push(value);
      }
      return `blob:${rasterInputs.length}`;
    });
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);

    const originalImage = globalThis.Image;
    class MockImage {
      decoding = "async";
      onerror: null | (() => void) = null;
      onload: null | (() => void) = null;

      set src(_value: string) {
        this.onload?.();
      }
    }
    globalThis.Image = MockImage as unknown as typeof Image;

    try {
      await exportElementAsImage(element, "stale.png");
      element.querySelector("[data-epoch-status]")?.remove();
      await exportElementAsImage(element, "without-epoch.png");

      expect(rasterInputs).toHaveLength(2);
      expect(await readBlobText(rasterInputs[0])).toContain(
        'data-epoch-status="stale"',
      );
      expect(await readBlobText(rasterInputs[1])).not.toContain(
        "data-epoch-status",
      );
    } finally {
      globalThis.Image = originalImage;
      element.remove();
    }
  });
});

function readBlobText(blob: Blob | undefined): Promise<string> {
  if (!blob) {
    return Promise.reject(new Error("expected a raster input blob"));
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("blob read failed"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}
