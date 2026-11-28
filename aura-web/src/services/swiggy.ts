import { Capacitor } from '@capacitor/core';
import { apiGet, apiSend } from './api';
import { AuraPhone } from '../native/phone';

/**
 * The user's Swiggy account (official Swiggy Builders Club API). Connecting opens Swiggy's own sign-in page (phone +
 * OTP) in the browser; Swiggy sends it back to AURA's server, which keeps the sign-in. AURA then searches, fills the
 * Swiggy / Instamart cart and reads orders through Swiggy itself. It never places orders or pays.
 */
export type SwiggyState = 'checking' | 'connected' | 'not_connected' | 'off' | 'error';

export async function swiggyStatus(): Promise<SwiggyState> {
  try {
    const s = await apiGet<{ configured?: boolean; connected?: boolean }>('/swiggy/status');
    if (!s.configured) return 'off';
    return s.connected ? 'connected' : 'not_connected';
  } catch {
    return 'error';
  }
}

/** Opens Swiggy's sign-in page. The status changes once the user finishes there and comes back. */
export async function connectSwiggy(): Promise<void> {
  const { authorizeUrl } = await apiSend<{ authorizeUrl: string }>('POST', '/swiggy/connect');
  if (!authorizeUrl?.startsWith('https://')) throw new Error('Swiggy sign-in is unavailable right now.');
  if (Capacitor.isNativePlatform()) await AuraPhone.openUrl({ url: authorizeUrl });
  else window.open(authorizeUrl, '_blank', 'noopener');
}

export async function disconnectSwiggy(): Promise<void> {
  await apiSend('POST', '/swiggy/disconnect');
}
