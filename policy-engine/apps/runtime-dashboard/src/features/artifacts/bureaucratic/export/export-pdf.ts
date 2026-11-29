import { trackExportTriggered } from "@/shared/telemetry/extendedEvents";

export function printBureaucraticHtml(checkedHtml: string): void {
  const frame = document.createElement("iframe");
  frame.setAttribute("sandbox", "allow-same-origin allow-modals");
  frame.setAttribute("aria-hidden", "true");
  frame.tabIndex = -1;
  frame.style.cssText = "position:fixed;width:0;height:0;border:0";
  frame.srcdoc = checkedHtml;
  frame.addEventListener(
    "load",
    () => {
      const printWindow = frame.contentWindow;
      if (!printWindow) {
        frame.remove();
        return;
      }
      printWindow.addEventListener("afterprint", () => frame.remove(), {
        once: true,
      });
      trackExportTriggered("pdf");
      printWindow.print();
    },
    { once: true },
  );
  document.body.append(frame);
}
