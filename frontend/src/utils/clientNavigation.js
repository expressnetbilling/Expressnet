// Axios interceptors do not run inside a React component, so they cannot use
// React Router directly.  This event lets them request an in-app transition
// without forcing the browser to reload the entire single-page application.
export const CLIENT_NAVIGATION_EVENT = 'expressnet:client-navigation';
export const TENANT_SESSION_EXPIRED_EVENT = 'expressnet:tenant-session-expired';
export const ADMIN_SESSION_EXPIRED_EVENT = 'expressnet:admin-session-expired';

export function navigateClient(target, { replace = true } = {}) {
  window.dispatchEvent(new CustomEvent(CLIENT_NAVIGATION_EVENT, {
    detail: { target, replace },
  }));
}
