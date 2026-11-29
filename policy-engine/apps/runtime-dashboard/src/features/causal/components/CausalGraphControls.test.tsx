import { screen } from "@testing-library/react";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";

import type { LayoutAlgorithm, OverlayMode } from "../types";
import { CausalGraphControls } from "./CausalGraphControls";

const defaultProps = {
  layout: "hierarchical" as LayoutAlgorithm,
  overlay: "none" as OverlayMode,
  onLayoutChange: vi.fn(),
  onOverlayChange: vi.fn(),
  onZoomIn: vi.fn(),
  onZoomOut: vi.fn(),
  onFitView: vi.fn(),
};

describe("CausalGraphControls", () => {
  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it.each([
    ["en", "Overlay"],
    ["uk", "Накладка"],
  ])("labels the overlay selector in %s", (locale, label) => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);

    renderWithProviders(<CausalGraphControls {...defaultProps} />);

    expect(screen.getByRole("combobox", { name: label })).toHaveValue("none");
  });

  it("keeps the selected layout exposed and the zoom targets at least 24px", () => {
    renderWithProviders(<CausalGraphControls {...defaultProps} />);

    const selectedLayout = screen.getByRole("button", {
      name: "Hierarchical",
    });
    expect(selectedLayout).toHaveAttribute("aria-pressed", "true");
    expect(selectedLayout).toHaveClass("border-accent", "text-[var(--text)]");
    expect(selectedLayout).not.toHaveClass("text-white");

    expect(screen.getByRole("button", { name: "Zoom in" })).toHaveClass(
      "size-6",
    );
    expect(screen.getByRole("button", { name: "Zoom out" })).toHaveClass(
      "size-6",
    );
  });
});
