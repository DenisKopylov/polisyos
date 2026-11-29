import { afterEach, describe, expect, it, vi } from "vitest";

import { printBureaucraticHtml } from "./export-pdf";

const { trackExportTriggered } = vi.hoisted(() => ({
  trackExportTriggered: vi.fn(),
}));

vi.mock("@/shared/telemetry/extendedEvents", () => ({ trackExportTriggered }));

describe("bureaucratic browser printing", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    document.querySelector("iframe")?.remove();
  });

  it("prints the supplied HTML in isolation and removes the frame after printing", () => {
    const checkedHtml =
      '<!doctype html><html lang="uk"><title>Document</title><h1>Document</h1></html>';
    printBureaucraticHtml(checkedHtml);

    const frame = document.querySelector("iframe");
    const printWindow = frame?.contentWindow;
    if (!frame || !printWindow) throw new Error("Expected a print frame");
    const print = vi.spyOn(printWindow, "print").mockReturnValue(undefined);
    const parentPrint = vi.spyOn(window, "print").mockReturnValue(undefined);
    expect(frame.srcdoc).toBe(checkedHtml);
    expect(print).not.toHaveBeenCalled();

    frame.dispatchEvent(new Event("load"));
    expect(print).toHaveBeenCalledOnce();
    expect(parentPrint).not.toHaveBeenCalled();
    expect(trackExportTriggered).toHaveBeenCalledWith("pdf");
    expect(frame.isConnected).toBe(true);

    printWindow.dispatchEvent(new Event("afterprint"));
    expect(frame.isConnected).toBe(false);
  });
});
