// Subpath, embed-mode, and host theme-sync helpers so Paper Agent works both standalone at `/`
// and seamlessly embedded behind any reverse-proxy prefix (announced via <meta name="pa-base" />).
function readBase() {
  if (typeof document === 'undefined') return '';
  const raw = document.querySelector('meta[name="pa-base"]')?.getAttribute('content')?.trim() || '';
  if (!raw || raw === '/') return '';
  return '/' + raw.replace(/^\/+|\/+$/g, '');
}

export const BASE = readBase();
export const API_URL = `${BASE}/api`;
export const withBase = (path) => `${BASE}${path.startsWith('/') ? path : `/${path}`}`;

const EMBED_KEY = 'pa_embed_mode';
const THEME_KEY = 'pa_embed_theme';

export function isEmbedMode() {
  if (typeof window === 'undefined') return false;
  const param = new URLSearchParams(window.location.search).get('embed');
  try {
    if (param === '1') {
      sessionStorage.setItem(EMBED_KEY, '1');
      return true;
    }
    if (param === '0') {
      sessionStorage.removeItem(EMBED_KEY);
      return false;
    }
    if (sessionStorage.getItem(EMBED_KEY) === '1' && window.self !== window.top) {
      return true;
    }
  } catch {
    return param === '1';
  }
  return false;
}

export function applyThemeOverride(theme) {
  if (typeof document === 'undefined') return;
  if (theme === 'dark' || theme === 'light') {
    document.documentElement.setAttribute('data-theme', theme);
    try {
      sessionStorage.setItem(THEME_KEY, theme);
    } catch {
      // ignore storage errors
    }
  }
}

let _themeSyncBound = false;

export function initThemeSync() {
  if (typeof window === 'undefined') return;
  const params = new URLSearchParams(window.location.search);
  const fromQuery = params.get('theme');
  if (fromQuery === 'dark' || fromQuery === 'light') {
    applyThemeOverride(fromQuery);
  } else {
    try {
      const saved = sessionStorage.getItem(THEME_KEY);
      if ((saved === 'dark' || saved === 'light') && window.self !== window.top) {
        document.documentElement.setAttribute('data-theme', saved);
      }
    } catch {
      // ignore
    }
  }
  if (_themeSyncBound) return;
  _themeSyncBound = true;
  window.addEventListener('message', (event) => {
    if (event.origin !== window.location.origin) return;
    const data = event.data;
    if (data && data.type === 'pa:theme' && (data.theme === 'dark' || data.theme === 'light')) {
      applyThemeOverride(data.theme);
    }
  });
}

export function standaloneHref() {
  if (typeof window === 'undefined') return withBase('/');
  const url = new URL(window.location.href);
  url.searchParams.delete('embed');
  url.searchParams.delete('theme');
  return url.pathname + (url.search || '') + (url.hash || '');
}
