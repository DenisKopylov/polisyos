import {
  createContext,
  type PropsWithChildren,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { TextPresentationProvider } from "@polisyos/atlas-ui";

import {
  formatIcuMessage,
  formatIcuRichMessage,
  type MessageValues,
} from "./messages/icu-messages";
import governanceCopy from "./messages/governance-copy.json" with { type: "json" };
import type { ProductLocale } from "./locale";
import {
  isProductLocale,
  persistLocale,
  PRIMARY_LOCALE,
  resolveLocale,
} from "./locale";
import en from "./locales/en.json" with { type: "json" };
import uk from "./locales/uk.json" with { type: "json" };
import {
  applyLocaleTypography,
  applyTypographyToReactNode,
  type LocaleTypographyOptions,
} from "./typography/typography";

const catalogs = { en, uk } as const;
const authoredCatalog = catalogs[PRIMARY_LOCALE];

type LabelMapName = keyof typeof en.labels;

type I18nContextValue = {
  locale: ProductLocale;
  setLocale: (locale: ProductLocale) => void;
  t: (
    path: string,
    vars?: MessageValues,
    options?: LocaleTypographyOptions,
  ) => string;
  rich: (
    path: string,
    vars?: Record<string, unknown>,
    options?: LocaleTypographyOptions,
  ) => ReactNode;
  label: (
    mapName: LabelMapName,
    value: string | null | undefined,
    fallback?: string,
  ) => string;
};

const I18nContext = createContext<I18nContextValue | null>(null);

function humanize(value: string): string {
  return value
    .replace(/[_.-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function readPathValue(source: unknown, path: string): string | null {
  if (!source || typeof source !== "object") {
    return null;
  }

  const entries = source as Record<string, unknown>;
  const exact = Object.hasOwn(entries, path) ? entries[path] : undefined;
  if (typeof exact === "string") {
    return exact;
  }

  const separator = path.indexOf(".");
  if (separator === -1) {
    return null;
  }

  const segment = path.slice(0, separator);
  return Object.hasOwn(entries, segment)
    ? readPathValue(entries[segment], path.slice(separator + 1))
    : null;
}

function createI18nContextValue(
  locale: ProductLocale,
  setLocale: (locale: ProductLocale) => void,
): I18nContextValue {
  const catalog = catalogs[locale];

  function message(path: string): string {
    const candidate = readPathValue(catalog, path);
    // A translation alone cannot change the claim made by these read-only
    // projections. Pin the complete ICU source before formatting text or ARIA.
    if (Object.hasOwn(governanceCopy, path)) {
      const expected =
        governanceCopy[path as keyof typeof governanceCopy][locale];
      if (candidate !== expected) return expected;
    }
    return candidate ?? readPathValue(authoredCatalog, path) ?? path;
  }

  return {
    locale,
    setLocale,
    t: (path, vars, options) => {
      const translated = message(path);
      return applyLocaleTypography(
        formatIcuMessage(translated, locale, vars),
        locale,
        options,
      );
    },
    rich: (path, vars, options) => {
      const translated = message(path);
      return applyTypographyToReactNode(
        formatIcuRichMessage(translated, locale, vars) as ReactNode,
        locale,
        options,
      );
    },
    label: (mapName, value, fallback) => {
      if (!value) {
        return fallback ?? "-";
      }
      const direct =
        readPathValue(catalog.labels[mapName], value) ??
        readPathValue(authoredCatalog.labels[mapName], value);
      if (direct) {
        return applyLocaleTypography(direct, locale);
      }
      return applyLocaleTypography(fallback ?? humanize(value), locale);
    },
  };
}

export function LocaleProvider({ children }: PropsWithChildren) {
  const [locale, setLocaleState] = useState<ProductLocale>(() =>
    resolveLocale(),
  );

  const setLocale = useCallback((nextLocale: ProductLocale) => {
    if (isProductLocale(nextLocale)) {
      setLocaleState(nextLocale);
    }
  }, []);

  useEffect(() => {
    persistLocale(locale);
    document.documentElement.lang = locale;
  }, [locale]);

  const value = useMemo<I18nContextValue>(
    () => createI18nContextValue(locale, setLocale),
    [locale, setLocale],
  );

  return (
    <I18nContext.Provider value={value}>
      <TextPresentationProvider
        locale={locale}
        transform={(node, presentationLocale, options) =>
          applyTypographyToReactNode(
            node,
            presentationLocale as ProductLocale,
            options,
          )
        }
      >
        {children}
      </TextPresentationProvider>
    </I18nContext.Provider>
  );
}

export function useOptionalI18n(): I18nContextValue {
  const context = useContext(I18nContext);
  return context ?? createI18nContextValue(resolveLocale(), () => undefined);
}

export function useI18n(): I18nContextValue {
  const context = useContext(I18nContext);
  if (!context) {
    throw new Error("useI18n must be used within LocaleProvider");
  }
  return context;
}
