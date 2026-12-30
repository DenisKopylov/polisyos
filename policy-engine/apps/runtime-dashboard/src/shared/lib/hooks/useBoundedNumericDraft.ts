import { useCallback, useLayoutEffect, useRef, useState } from "react";

export type NumericDraftBounds = Readonly<{
  min: number;
  max: number;
  integer?: boolean;
}>;

export type BoundedNumericDraft = {
  draft: string;
  acceptedValue: number;
  valid: boolean;
  onDraftChange: (draft: string) => void;
  reset: (value: number) => void;
};

type NumericDraftState = Pick<
  BoundedNumericDraft,
  "draft" | "acceptedValue"
> & {
  draftLocale: string;
};

/** Return whether a finite number satisfies the field's request bounds.

Args:
  value: Numeric value to check.
  bounds: Inclusive numeric limits and optional integer requirement.

Returns:
  Whether `value` can be sent to the field's request consumer.
*/
export function isBoundedNumericValue(
  value: number,
  bounds: NumericDraftBounds,
): boolean {
  return (
    Number.isFinite(value) &&
    value >= bounds.min &&
    value <= bounds.max &&
    (!bounds.integer || Number.isSafeInteger(value))
  );
}

function decimalIdentity(text: string): string {
  // Compare the decimal request a user entered with what JSON will transmit.
  // Never expand an exponent into a (potentially very large) run of zeroes.
  const [mantissa = "", exponent = "0"] = text.split(/[eE]/);
  const unsigned = mantissa.replace(/^[+-]/, "");
  const point = unsigned.indexOf(".");
  const digits = unsigned.replace(".", "");
  const start = digits.search(/[1-9]/);
  if (start < 0) {
    return "0";
  }
  let end = digits.length;
  while (digits[end - 1] === "0") end -= 1;
  const scale = Number(exponent) + (point < 0 ? digits.length : point) - start;
  const sign = mantissa.startsWith("-") ? "-" : "";
  return `${sign}${digits.slice(start, end)}e${scale}`;
}

function parseNumericDraft(
  draft: string,
  bounds: NumericDraftBounds,
  locale: string,
): number | null {
  const normalized = draft.trim();
  if (normalized.length === 0) {
    return null;
  }

  const decimalSeparator = getDecimalSeparator(locale);
  const escapedDecimal = decimalSeparator.replace(
    /[.*+?^${}()|[\]\\]/g,
    "\\$&",
  );
  const numericPattern = new RegExp(
    `^[+-]?(?:\\d+(?:${escapedDecimal}\\d+)?|${escapedDecimal}\\d+)(?:e[+-]?\\d+)?$`,
    "i",
  );
  if (!numericPattern.test(normalized)) {
    return null;
  }

  const canonical =
    decimalSeparator === "."
      ? normalized
      : normalized.replace(decimalSeparator, ".");
  const value = Number(canonical);
  if (
    !isBoundedNumericValue(value, bounds) ||
    decimalIdentity(canonical) !== decimalIdentity(String(value))
  ) {
    return null;
  }

  return value === 0 ? 0 : value;
}

function getDecimalSeparator(locale: string): string {
  return (
    new Intl.NumberFormat(locale)
      .formatToParts(1.1)
      .find((part) => part.type === "decimal")?.value ?? "."
  );
}

function formatNumericDraft(value: number, locale: string): string {
  const decimalSeparator = getDecimalSeparator(locale);
  return decimalSeparator === "."
    ? String(value)
    : String(value).replace(".", decimalSeparator);
}

function reformatNumericDraft(
  draft: string,
  sourceLocale: string,
  targetLocale: string,
): string {
  const sourceSeparator = getDecimalSeparator(sourceLocale);
  const targetSeparator = getDecimalSeparator(targetLocale);
  return sourceSeparator === targetSeparator
    ? draft
    : draft.replace(sourceSeparator, targetSeparator);
}

/**
 * Keep locale-aware input text separate from its accepted numeric value.
 *
 * Args:
 *   initialValue: Initial value shown in the input.
 *   bounds: Inclusive request bounds and optional integer constraint.
 *   locale: Active input locale used for the decimal separator.
 *
 * Returns:
 *   Draft text, the last accepted numeric value, a current validity flag, and
 *   callbacks for editing the draft or resetting it from a selected value.
 *
 * Text inputs preserve the user's draft so an unsupported separator cannot be
 * silently removed by the browser. Empty, malformed, and out-of-range values
 * remain drafts and set `valid` to false so consumers can refuse the request.
 */
export function useBoundedNumericDraft(
  initialValue: number,
  bounds: NumericDraftBounds,
  locale = "en",
): BoundedNumericDraft {
  const activeLocale = useRef(locale);
  useLayoutEffect(() => {
    activeLocale.current = locale;
  }, [locale]);

  const [state, setState] = useState<NumericDraftState>(() => {
    const draft = formatNumericDraft(initialValue, locale);
    const acceptedValue = parseNumericDraft(draft, bounds, locale);
    return {
      draft,
      acceptedValue: acceptedValue ?? bounds.min,
      draftLocale: locale,
    };
  });

  const onDraftChange = useCallback(
    (draft: string) => {
      const draftLocale = activeLocale.current;
      setState((current) => {
        const parsedValue = parseNumericDraft(draft, bounds, draftLocale);
        return {
          draft,
          acceptedValue: parsedValue ?? current.acceptedValue,
          draftLocale,
        };
      });
    },
    [bounds.integer, bounds.max, bounds.min],
  );

  const reset = useCallback(
    (value: number) => {
      const draftLocale = activeLocale.current;
      setState((current) => {
        const draft = formatNumericDraft(value, draftLocale);
        const parsedValue = parseNumericDraft(draft, bounds, draftLocale);
        return {
          draft,
          acceptedValue: parsedValue ?? current.acceptedValue,
          draftLocale,
        };
      });
    },
    [bounds.integer, bounds.max, bounds.min],
  );

  const parsedValue = parseNumericDraft(state.draft, bounds, state.draftLocale);
  return {
    ...state,
    draft:
      parsedValue === null || state.draftLocale === locale
        ? state.draft
        : reformatNumericDraft(state.draft, state.draftLocale, locale),
    acceptedValue: parsedValue ?? state.acceptedValue,
    valid: parsedValue !== null,
    onDraftChange,
    reset,
  };
}
