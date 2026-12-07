export const AUTO_CONSENT_KEY = 'teamflow.autoConsent.v1';

export function readAutoConsent(): boolean {
  try {
    return window.localStorage.getItem(AUTO_CONSENT_KEY) === '1';
  } catch {
    return false;
  }
}

export function writeAutoConsent(enabled: boolean): void {
  try {
    if (enabled) window.localStorage.setItem(AUTO_CONSENT_KEY, '1');
    else window.localStorage.removeItem(AUTO_CONSENT_KEY);
  } catch {
    /* ignore storage quota failures */
  }
}
