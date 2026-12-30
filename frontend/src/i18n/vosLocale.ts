export type Locale = 'zh-CN' | 'en' | 'zh-TW' | 'fr' | 'ru';
export type Language = 'auto' | Locale;

const LOCALE_RE = /^[a-z]{2,3}(?:[-_][a-z0-9]{2,8})*$/i;
const LOCALE_VALUE_FIELDS = ['locale', 'lang', 'language'] as const;
const WRAPPER_FIELDS = ['value', 'data', 'state', 'preferences', 'app'] as const;
const STORAGE_SUFFIXES = ['-preferences-locale', '-app-locale'] as const;
const STORAGE_ROOT_KEYS = ['preferences-locale', 'app-locale'] as const;

interface VOSLocaleBridge {
  getState?: () => Promise<{ locale?: unknown } | { value?: unknown } | undefined>;
  broadcast?: {
    on?: (
      event: 'locale-change',
      handler: (state: { locale?: unknown } | { value?: unknown }) => void
    ) => (() => void) | void;
  };
}

function vosPlatform(): VOSLocaleBridge | undefined {
  if (typeof window === 'undefined') return undefined;
  return (window as unknown as { vos_platform?: VOSLocaleBridge }).vos_platform;
}

export function normalizeVOSLocale(value: unknown): Locale | null {
  if (typeof value !== 'string') return null;
  const normalized = value.trim().replace(/_/g, '-').toLowerCase();
  if (!LOCALE_RE.test(normalized)) return null;
  if (normalized === 'auto') return null;
  if (/^zh-(?:tw|hk|mo|hant)(?:-|$)/.test(normalized)) return 'zh-TW';
  if (normalized.startsWith('zh')) return 'zh-CN';
  if (normalized.startsWith('en')) return 'en';
  if (normalized.startsWith('fr')) return 'fr';
  if (normalized.startsWith('ru')) return 'ru';
  return null;
}

function extractLocaleValue(value: unknown, depth = 0): string | null {
  if (depth > 5 || value == null) return null;
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) {
    for (const item of value) {
      const found = extractLocaleValue(item, depth + 1);
      if (found) return found;
    }
    return null;
  }
  if (typeof value !== 'object') return null;
  const record = value as Record<string, unknown>;
  for (const key of LOCALE_VALUE_FIELDS) {
    if (key in record) {
      const found = extractLocaleValue(record[key], depth + 1);
      if (found) return found;
    }
  }
  for (const key of WRAPPER_FIELDS) {
    if (key in record) {
      const found = extractLocaleValue(record[key], depth + 1);
      if (found) return found;
    }
  }
  return null;
}

function parseStoredLocale(raw: string | null): Locale | null {
  if (!raw) return null;
  let decoded: unknown = raw;
  try {
    decoded = JSON.parse(raw);
  } catch {
    // Plain string values are the common case.
  }
  return normalizeVOSLocale(extractLocaleValue(decoded));
}

function localeStorageKeys(): string[] {
  if (typeof window === 'undefined') return [];
  const keys = new Set<string>(STORAGE_ROOT_KEYS);
  try {
    for (let i = 0; i < window.localStorage.length; i += 1) {
      const key = window.localStorage.key(i);
      if (!key) continue;
      if (STORAGE_SUFFIXES.some((suffix) => key.endsWith(suffix))) keys.add(key);
    }
  } catch {
    // localStorage can be blocked; bridge values still work.
  }
  return Array.from(keys);
}

export function detectVOSLocaleFromStorage(): Locale | null {
  if (typeof window === 'undefined') return null;
  for (const key of localeStorageKeys()) {
    try {
      const locale = parseStoredLocale(window.localStorage.getItem(key));
      if (locale) return locale;
    } catch {
      // Skip unreadable keys.
    }
  }
  return null;
}

async function detectVOSLocaleFromBridge(): Promise<Locale | null> {
  const bridge = vosPlatform();
  if (!bridge?.getState) return null;
  try {
    const state = await bridge.getState();
    return normalizeVOSLocale(extractLocaleValue(state));
  } catch {
    return null;
  }
}

export async function detectVOSLocale(): Promise<Locale | null> {
  return (await detectVOSLocaleFromBridge()) || detectVOSLocaleFromStorage();
}

export function resolveLanguage(language: Language, vosLocale: Locale | null): Locale {
  if (language !== 'auto') return language;
  if (vosLocale) return vosLocale;
  if (typeof navigator !== 'undefined') {
    const browser = normalizeVOSLocale(navigator.language);
    if (browser) return browser;
  }
  return 'zh-CN';
}

export function watchVOSLocale(onChange: (locale: Locale | null) => void): () => void {
  if (typeof window === 'undefined') return () => undefined;

  let disposed = false;
  let revision = 0;
  let latest: Locale | null = null;

  const publish = (locale: Locale | null, rev: number) => {
    if (disposed || rev < revision) return;
    revision = rev;
    latest = locale;
    onChange(locale);
  };

  const fromBridge = (state: unknown, rev: number) => {
    publish(normalizeVOSLocale(extractLocaleValue(state)), rev);
  };

  const fromStorage = () => {
    // The VOS bridge is authoritative; storage is only a fallback.
    if (!vosPlatform()?.getState) publish(detectVOSLocaleFromStorage(), revision);
  };

  let unsubscribe: (() => void) | void;
  const bridge = vosPlatform();
  if (bridge?.broadcast?.on) {
    unsubscribe = bridge.broadcast.on('locale-change', (state) => {
      fromBridge(state, revision + 1);
    });
  }
  void detectVOSLocaleFromBridge().then((locale) => {
    if (latest === null) publish(locale, revision + 1);
  });

  const onStorage = (event: StorageEvent) => {
    if (!event.key || localeStorageKeys().includes(event.key)) fromStorage();
  };
  window.addEventListener('storage', onStorage);
  window.addEventListener('focus', fromStorage);

  let attempts = 0;
  const timer = window.setInterval(() => {
    attempts += 1;
    if (vosPlatform()?.getState || attempts >= 30 || disposed) {
      window.clearInterval(timer);
      void detectVOSLocale().then((locale) => publish(locale, revision + 1));
    }
  }, 50);

  return () => {
    disposed = true;
    window.clearInterval(timer);
    window.removeEventListener('storage', onStorage);
    window.removeEventListener('focus', fromStorage);
    if (typeof unsubscribe === 'function') unsubscribe();
  };
}
