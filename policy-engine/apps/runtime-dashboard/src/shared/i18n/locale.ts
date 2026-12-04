export const SUPPORTED_LOCALES = ["en", "uk"] as const;
export const [PRIMARY_LOCALE, ...TRANSLATED_LOCALES] = SUPPORTED_LOCALES;
export const LEGACY_CONTINUITY_LOCALE = "ru" as const;

export type ProductLocale = (typeof SUPPORTED_LOCALES)[number];
export type LegacyContinuityLocale = typeof LEGACY_CONTINUITY_LOCALE;
export type Locale = ProductLocale | LegacyContinuityLocale;

export const DEFAULT_LOCALE: ProductLocale = PRIMARY_LOCALE;
export const LOCALE_STORAGE_KEY = "polisyos.runtime.locale";

const INTL_LOCALE_BY_LOCALE: Record<Locale, string> = {
  en: "en-US",
  uk: "uk-UA",
  ru: "ru-RU",
};

export function isProductLocale(
  value: string | null | undefined,
): value is ProductLocale {
  return (
    value !== null &&
    value !== undefined &&
    SUPPORTED_LOCALES.includes(value as ProductLocale)
  );
}

function normalizeProductLocale(
  value: string | null | undefined,
): ProductLocale | null {
  if (value === null || value === undefined) {
    return null;
  }

  const match = /^(uk|en)(?:-[a-z]{2})?$/iu.exec(value);
  return match ? (match[1].toLowerCase() as ProductLocale) : null;
}

/** Read a declared content language independently of the product locale. */
export function readDeclaredLanguage(value: unknown): string | undefined {
  return typeof value === "string" &&
    value === value.trim() &&
    /^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$/u.test(value)
    ? value
    : undefined;
}

export function isLocale(value: string | null | undefined): value is Locale {
  return isProductLocale(value) || value === "ru";
}

export function readStoredLocale(): ProductLocale | null {
  if (typeof window === "undefined") {
    return null;
  }
  const raw = window.localStorage.getItem(LOCALE_STORAGE_KEY);
  return normalizeProductLocale(raw);
}

export function persistLocale(locale: ProductLocale): void {
  if (typeof window === "undefined" || !isProductLocale(locale)) {
    return;
  }
  window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
}

export function resolveLocale(explicit?: string | null): ProductLocale {
  if (explicit !== null && explicit !== undefined) {
    return normalizeProductLocale(explicit) ?? DEFAULT_LOCALE;
  }

  if (typeof window !== "undefined") {
    const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    if (stored !== null) {
      return normalizeProductLocale(stored) ?? DEFAULT_LOCALE;
    }
  }

  if (typeof navigator !== "undefined") {
    const preferredLocales = [
      ...(navigator.languages ?? []),
      navigator.language,
    ].filter(Boolean);

    for (const preferred of preferredLocales) {
      const preferredLocale = normalizeProductLocale(preferred);
      if (preferredLocale) {
        return preferredLocale;
      }
    }
  }

  return DEFAULT_LOCALE;
}

export function toIntlLocale(locale: Locale): string {
  return INTL_LOCALE_BY_LOCALE[locale];
}
