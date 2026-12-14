// Subpath and embed-mode helpers so Paper Agent works both at `/` and behind any
// reverse-proxy prefix (announced via <meta name="pa-base" content="/prefix" />).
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
