import { act, renderHook } from "@testing-library/react";

import {
  isBoundedNumericValue,
  useBoundedNumericDraft,
} from "./useBoundedNumericDraft";

describe("useBoundedNumericDraft", () => {
  it("keeps empty, malformed, and out-of-range text editable without accepting it", () => {
    const { result } = renderHook(() =>
      useBoundedNumericDraft(0.6, { min: 0, max: 1 }),
    );

    for (const draft of ["", "0,65", "1.01", "1e-999", "not a number"]) {
      act(() => result.current.onDraftChange(draft));

      expect(result.current.draft).toBe(draft);
      expect(result.current.acceptedValue).toBe(0.6);
      expect(result.current.valid).toBe(false);
    }
  });

  it("preserves decimal intent through JSON number conversion", () => {
    const { result } = renderHook(() =>
      useBoundedNumericDraft(0.6, { min: 0, max: 1 }),
    );
    for (const draft of [
      "1.00000000000000001",
      "0.999999999999999999",
      "4e-324",
    ]) {
      act(() => result.current.onDraftChange(draft));
      expect(result.current).toMatchObject({
        draft,
        valid: false,
        acceptedValue: 0.6,
      });
    }
    for (const draft of [".75", "+007.50000e-1", "7500e-4"]) {
      act(() => result.current.onDraftChange(draft));
      expect(result.current).toMatchObject({
        draft,
        valid: true,
        acceptedValue: 0.75,
      });
    }
  });

  it("accepts an explicit zero and resets both draft and accepted value", () => {
    const { result } = renderHook(() =>
      useBoundedNumericDraft(0.6, { min: 0, max: 1 }),
    );

    act(() => result.current.onDraftChange("0"));
    expect(result.current).toMatchObject({
      acceptedValue: 0,
      draft: "0",
      valid: true,
    });

    act(() => result.current.reset(0.4));
    expect(result.current).toMatchObject({
      acceptedValue: 0.4,
      draft: "0.4",
      valid: true,
    });
  });

  it("uses the active locale's decimal separator without stripping a comma", () => {
    const { result } = renderHook(() =>
      useBoundedNumericDraft(0.6, { min: 0, max: 1 }, "uk"),
    );
    expect(result.current.draft).toBe("0,6");

    act(() => result.current.onDraftChange("0,75"));
    expect(result.current).toMatchObject({
      acceptedValue: 0.75,
      draft: "0,75",
      valid: true,
    });

    act(() => result.current.onDraftChange("0.75"));
    expect(result.current).toMatchObject({
      acceptedValue: 0.75,
      draft: "0.75",
      valid: false,
    });

    act(() => result.current.reset(0.4));
    expect(result.current).toMatchObject({
      acceptedValue: 0.4,
      draft: "0,4",
      valid: true,
    });
  });

  it("keeps valid values and incomplete drafts stable across a live locale change", () => {
    const { result, rerender } = renderHook(
      ({ locale }) => useBoundedNumericDraft(0.6, { min: 0, max: 1 }, locale),
      { initialProps: { locale: "en" } },
    );
    const reset = result.current.reset;

    act(() => result.current.onDraftChange("0.6500"));
    expect(result.current).toMatchObject({
      acceptedValue: 0.65,
      draft: "0.6500",
      valid: true,
    });

    rerender({ locale: "uk" });
    expect(result.current).toMatchObject({
      acceptedValue: 0.65,
      draft: "0,6500",
      valid: true,
    });
    expect(result.current.reset).toBe(reset);

    act(() => result.current.reset(0.4));
    expect(result.current).toMatchObject({
      acceptedValue: 0.4,
      draft: "0,4",
      valid: true,
    });

    act(() => result.current.onDraftChange("0,"));
    expect(result.current).toMatchObject({
      acceptedValue: 0.4,
      draft: "0,",
      valid: false,
    });

    rerender({ locale: "en" });
    expect(result.current).toMatchObject({
      acceptedValue: 0.4,
      draft: "0,",
      valid: false,
    });
    expect(result.current.reset).toBe(reset);
  });

  it("accepts zero with an exponent without treating exponent digits as underflow", () => {
    const { result } = renderHook(() =>
      useBoundedNumericDraft(0.6, { min: 0, max: 1 }),
    );

    act(() => result.current.onDraftChange("0e2"));
    expect(result.current).toMatchObject({
      acceptedValue: 0,
      draft: "0e2",
      valid: true,
    });
  });

  it("enforces integer and bounded request values", () => {
    const { result } = renderHook(() =>
      useBoundedNumericDraft(5, { min: 1, max: 50, integer: true }),
    );

    act(() => result.current.onDraftChange("1.5"));
    expect(result.current).toMatchObject({
      acceptedValue: 5,
      draft: "1.5",
      valid: false,
    });

    act(() => result.current.onDraftChange("1.00000000000000001"));
    expect(result.current.valid).toBe(false);
    expect(result.current.acceptedValue).toBe(5);

    act(() => result.current.onDraftChange("50"));
    expect(result.current).toMatchObject({
      acceptedValue: 50,
      draft: "50",
      valid: true,
    });

    act(() => result.current.onDraftChange("51"));
    expect(result.current).toMatchObject({
      acceptedValue: 50,
      draft: "51",
      valid: false,
    });
  });

  it("validates values passed by an already selected plan", () => {
    const bounds = { min: 0, max: 1 } as const;

    expect(isBoundedNumericValue(0, bounds)).toBe(true);
    expect(isBoundedNumericValue(1, bounds)).toBe(true);
    expect(isBoundedNumericValue(1.01, bounds)).toBe(false);
    expect(isBoundedNumericValue(Number.NaN, bounds)).toBe(false);
  });

  it("revalidates current text when bounds change and ignores unstable object identity", () => {
    const { result, rerender } = renderHook(
      ({ max }) => useBoundedNumericDraft(5, { min: 1, max, integer: true }),
      { initialProps: { max: 50 } },
    );
    const initialReset = result.current.reset;

    rerender({ max: 50 });
    expect(result.current.reset).toBe(initialReset);

    act(() => result.current.onDraftChange("20"));
    expect(result.current.valid).toBe(true);
    rerender({ max: 10 });
    expect(result.current).toMatchObject({
      acceptedValue: 20,
      draft: "20",
      valid: false,
    });
  });
});
