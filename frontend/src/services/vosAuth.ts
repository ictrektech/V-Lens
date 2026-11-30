/**
 * VOS OIDC fastpath for V-Lens.
 *
 * Mirrors v-office `utils/vos/fastpath.ts`: the VOS portal injects
 * `window.vos_platform.api.v1000.oauth2` into same-origin iframes, and the app
 * runs a standard PKCE (authorization_code + S256) exchange in the page. The
 * access token stays in memory and is refreshed silently.
 *
 * Outside VOS (local dev, NAS deployment) the bridge is absent and every call
 * returns null; the backend runs in VOS_MODE=false and does not ask for tokens.
 */

interface VOSTokenSet {
  access_token: string;
  token_type?: string;
  expires_in?: number;
  refresh_token?: string;
}

interface VOSOAuth2 {
  authorize(params: {
    client_id: string;
    response_type: 'code';
    scope: string;
    state: string;
    code_challenge: string;
    code_challenge_method: 'S256';
  }): Promise<{ code: string; state?: string }>;
  token(params: {
    grant_type: 'authorization_code' | 'refresh_token';
    code?: string;
    code_verifier?: string;
    refresh_token?: string;
    client_id: string;
  }): Promise<VOSTokenSet>;
}

declare global {
  interface Window {
    vos_platform?: {
      api?: { v1000?: { oauth2?: VOSOAuth2 } };
    };
  }
}

const CLIENT_ID = 'com.ictrek.v-lens';
const SCOPE = 'openid profile email';
const EXPIRY_MARGIN_MS = 60_000;
const DETECT_TIMEOUT_MS = 3_000;

let tokenSet: VOSTokenSet | null = null;
let expiresAt = 0;
let pending: Promise<string | null> | null = null;

function oauth2(): VOSOAuth2 | null {
  if (typeof window === 'undefined') return null;
  const api = window.vos_platform?.api?.v1000?.oauth2;
  if (!api?.authorize || !api?.token) return null;
  return api;
}

function toBase64Url(bytes: Uint8Array): string {
  let raw = '';
  for (const byte of bytes) raw += String.fromCharCode(byte);
  return btoa(raw).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function randomBase64Url(byteLength = 32): string {
  const bytes = new Uint8Array(byteLength);
  crypto.getRandomValues(bytes);
  return toBase64Url(bytes);
}

async function s256(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  return toBase64Url(new Uint8Array(digest));
}

function remember(set: VOSTokenSet): void {
  tokenSet = set;
  expiresAt = Date.now() + (set.expires_in ?? 3600) * 1000;
}

async function acquire(): Promise<string | null> {
  const api = oauth2();
  if (!api) return null;
  try {
    if (tokenSet?.refresh_token) {
      const refreshed = await api.token({
        grant_type: 'refresh_token',
        refresh_token: tokenSet.refresh_token,
        client_id: CLIENT_ID,
      });
      if (refreshed?.access_token) {
        remember(refreshed);
        return refreshed.access_token;
      }
    }

    const verifier = randomBase64Url(48);
    const { code } = await api.authorize({
      client_id: CLIENT_ID,
      response_type: 'code',
      scope: SCOPE,
      state: randomBase64Url(16),
      code_challenge: await s256(verifier),
      code_challenge_method: 'S256',
    });
    if (!code) return null;

    const granted = await api.token({
      grant_type: 'authorization_code',
      code,
      code_verifier: verifier,
      client_id: CLIENT_ID,
    });
    if (!granted?.access_token) return null;
    remember(granted);
    return granted.access_token;
  } catch (error) {
    // The app stays usable: the backend answers 401 until VOS sign-in succeeds.
    console.warn('[v-lens] VOS sign-in failed', error);
    return null;
  }
}

async function waitForOAuth2(timeoutMs = DETECT_TIMEOUT_MS): Promise<VOSOAuth2 | null> {
  const existing = oauth2();
  if (existing) return existing;
  // VOS injects the bridge after the iframe loads; only wait when embedded.
  if (typeof window === 'undefined' || window.parent === window) return null;
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    const api = oauth2();
    if (api) return api;
  }
  return null;
}

export function isVOSHosted(): boolean {
  return oauth2() !== null;
}

export async function getVOSAccessToken(): Promise<string | null> {
  if (tokenSet && expiresAt - EXPIRY_MARGIN_MS > Date.now()) return tokenSet.access_token;
  if (!oauth2()) return null;
  if (!pending) {
    pending = acquire().finally(() => {
      pending = null;
    });
  }
  return pending;
}

export async function ensureVOSSession(): Promise<void> {
  if (tokenSet) return;
  if (!oauth2() && !(await waitForOAuth2())) return;
  await getVOSAccessToken();
}
