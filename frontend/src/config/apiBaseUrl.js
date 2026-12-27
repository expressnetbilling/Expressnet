const DEFAULT_API_BASE_URL = '/api';
const PUBLIC_BASE_DOMAIN = String(
  import.meta.env.VITE_PUBLIC_BASE_DOMAIN || import.meta.env.VITE_TENANT_BASE_DOMAIN || 'expressnetbilling.com',
).trim().toLowerCase().replace(/^https?:\/\//, '').replace(/\/.*$/, '').replace(/:\d+$/, '');
const APP_SUBDOMAIN = String(import.meta.env.VITE_APP_SUBDOMAIN || 'app').trim().toLowerCase();
const ADMIN_SUBDOMAIN = String(import.meta.env.VITE_ADMIN_SUBDOMAIN || 'admin').trim().toLowerCase();

function isTenantWorkspaceHost(hostname) {
  const host = String(hostname || '').trim().toLowerCase();
  const suffix = `.${PUBLIC_BASE_DOMAIN}`;
  if (!PUBLIC_BASE_DOMAIN || !host.endsWith(suffix)) return false;
  const label = host.slice(0, -suffix.length);
  return /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)
    && ![APP_SUBDOMAIN, ADMIN_SUBDOMAIN, 'www'].includes(label);
}

export function apiBaseUrl(value = import.meta.env.VITE_API_BASE_URL) {
  // A tenant workspace is a strict hostname boundary.  Keep its login and
  // authenticated API traffic same-origin even if a future deployment sets
  // VITE_API_BASE_URL to the platform/root hostname.
  if (typeof window !== 'undefined' && isTenantWorkspaceHost(window.location.hostname)) {
    return DEFAULT_API_BASE_URL;
  }
  const configured = String(value || '').trim().replace(/\/+$/, '');
  if (!configured) return DEFAULT_API_BASE_URL;

  // Axios treats a bare host such as "expressnetbilling.com/api" as a
  // relative path. Only accept explicit same-origin paths or full URLs.
  if (configured.startsWith('/')) return configured;
  if (/^https?:\/\//i.test(configured)) return configured;
  return DEFAULT_API_BASE_URL;
}
