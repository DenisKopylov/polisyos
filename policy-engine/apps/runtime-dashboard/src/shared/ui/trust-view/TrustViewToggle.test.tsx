import { useState, type PropsWithChildren } from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";

import { TrustViewToggle } from "./TrustViewToggle";
import { TrustViewBridgeProvider, type TrustViewMode } from "./TrustViewBridge";

function TestTrustViewProvider({ children }: PropsWithChildren) {
  const [mode, setMode] = useState<TrustViewMode>("off");
  return (
    <TrustViewBridgeProvider
      value={{
        closeInspector: () => undefined,
        cycleMode: () =>
          setMode((current) =>
            current === "off"
              ? "compact"
              : current === "compact"
                ? "expanded"
                : "off",
          ),
        density: "comfortable",
        inspectorSubject: null,
        mode,
        openInspector: () => undefined,
        setMode,
      }}
    >
      {children}
    </TrustViewBridgeProvider>
  );
}

describe("TrustViewToggle", () => {
  it("cycles off, compact and expanded modes with an explicit label", async () => {
    window.history.replaceState(null, "", "/runs/run_1");
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const user = userEvent.setup();

    render(
      <LocaleProvider>
        <TestTrustViewProvider>
          <TrustViewToggle />
        </TestTrustViewProvider>
      </LocaleProvider>,
    );

    const button = screen.getByRole("button");
    expect(button).toHaveAttribute("data-mode", "off");
    expect(button).toHaveTextContent("Evidence and checks: Hidden");
    expect(button).toHaveAttribute(
      "aria-label",
      "Evidence and checks detail: Hidden. Press to change the mode.",
    );
    expect(button).toHaveAttribute("aria-pressed", "false");

    await user.click(button);
    expect(button).toHaveAttribute("data-mode", "compact");
    expect(button).toHaveTextContent("Evidence and checks: Brief");
    expect(button).toHaveAttribute(
      "aria-label",
      "Evidence and checks detail: Brief. Press to change the mode.",
    );
    expect(button).toHaveAttribute("aria-pressed", "true");

    await user.click(button);
    expect(button).toHaveAttribute("data-mode", "expanded");
    expect(button).toHaveTextContent("Evidence and checks: Detailed");
    expect(button).toHaveAttribute(
      "aria-label",
      "Evidence and checks detail: Detailed. Press to change the mode.",
    );
    expect(button).toHaveAttribute("aria-pressed", "true");

    await user.click(button);
    expect(button).toHaveAttribute("data-mode", "off");
    expect(button).toHaveAttribute("aria-pressed", "false");
  });
});
