import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { ConfigProvider } from 'antd';
import enUS from 'antd/locale/en_US';
import zhCN from 'antd/locale/zh_CN';
import zhTW from 'antd/locale/zh_TW';
import frFR from 'antd/locale/fr_FR';
import ruRU from 'antd/locale/ru_RU';
import { translate } from './messages';
import {
  detectVOSLocale,
  resolveLanguage,
  watchVOSLocale,
  type Language,
  type Locale,
} from './vosLocale';

const LANGUAGE_STORAGE_KEY = 'v-lens-language';

interface LocaleContextValue {
  language: Language;
  locale: Locale;
  vosLocale: Locale | null;
  setLanguage: (language: Language) => void;
  t: (key: string, vars?: Record<string, string | number>) => string;
}

const LocaleContext = createContext<LocaleContextValue>({
  language: 'auto',
  locale: 'zh-CN',
  vosLocale: null,
  setLanguage: () => undefined,
  t: (key) => key,
});

function readStoredLanguage(): Language {
  if (typeof window === 'undefined') return 'auto';
  try {
    const value = window.localStorage.getItem(LANGUAGE_STORAGE_KEY);
    if (value === 'auto' || value === 'zh-CN' || value === 'en' ||
        value === 'zh-TW' || value === 'fr' || value === 'ru') return value;
  } catch {
    // Ignore blocked storage.
  }
  return 'auto';
}

export function LocaleProvider({ children }: { children: ReactNode }) {
  const [language, setLanguageState] = useState<Language>(readStoredLanguage);
  const [vosLocale, setVosLocale] = useState<Locale | null>(null);
  const locale = resolveLanguage(language, vosLocale);

  useEffect(() => {
    let disposed = false;
    void detectVOSLocale().then((value) => {
      if (!disposed) setVosLocale(value);
    });
    const stop = watchVOSLocale((value) => {
      if (!disposed) setVosLocale(value);
    });
    return () => {
      disposed = true;
      stop();
    };
  }, []);

  const setLanguage = useCallback((value: Language) => {
    setLanguageState(value);
    try {
      if (typeof window !== 'undefined') {
        window.localStorage.setItem(LANGUAGE_STORAGE_KEY, value);
      }
    } catch {
      // Ignore blocked storage.
    }
  }, []);

  const t = useCallback(
    (key: string, vars?: Record<string, string | number>) => translate(locale, key, vars),
    [locale]
  );

  const value = useMemo(
    () => ({ language, locale, vosLocale, setLanguage, t }),
    [language, locale, vosLocale, setLanguage, t]
  );

  return (
    <LocaleContext.Provider value={value}>
      <ConfigProvider locale={{
        'zh-CN': zhCN, 'zh-TW': zhTW, fr: frFR, ru: ruRU, en: enUS,
      }[locale]}>{children}</ConfigProvider>
    </LocaleContext.Provider>
  );
}

export function useI18n(): LocaleContextValue {
  return useContext(LocaleContext);
}
