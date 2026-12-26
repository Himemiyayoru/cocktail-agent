import AsyncStorage from '@react-native-async-storage/async-storage';
import { Platform } from 'react-native';
import type { Purchase } from 'expo-iap';
import { API_BASE, apiRequest } from './api';

export const BOB_PRODUCT_ID = 'bob_monthly';
export const BOB_MONTHLY_PRICE = '$4.99'; // US reference only. Use fetchBobPrice() for checkout.
export const BOB_PRIVACY_URL = API_BASE + '/privacy';
export const BOB_TERMS_URL = Platform.OS === 'ios'
  ? 'https://www.apple.com/legal/internet-services/itunes/dev/stdeula/'
  : API_BASE + '/terms';

const TOKEN_KEY = '@bob_account_token';
const RECEIPT_TIMEOUT_MS = 80000;
const accountListeners = new Set<(value: BobAccess | null) => void>();
let revision = 0;

export function onAccountChange(listener: (value: BobAccess | null) => void) {
  accountListeners.add(listener);
  return () => { accountListeners.delete(listener); };
}

export type BobAccess = {
  accessToken: string;
  subscribed: boolean;
  freeChatsRemaining: number;
  freeChatsTotal: number;
};

type AccountResponse = {
  subscribed: boolean;
  free_chats_remaining: number;
  free_chats_total?: number;
  renewable_stores?: StorePlatform[];
};

function profile(data: AccountResponse, token: string): BobAccess {
  if (!token || typeof token !== 'string' || typeof data.subscribed !== 'boolean' ||
      !Number.isSafeInteger(data.free_chats_remaining) || data.free_chats_remaining < 0) {
    throw new Error('We couldn’t verify your account. Please sign in again.');
  }
  return {
    accessToken: token,
    subscribed: data.subscribed,
    freeChatsRemaining: data.free_chats_remaining,
    freeChatsTotal: data.free_chats_total ?? 3,
  };
}

function announce(session: BobAccess | null) {
  revision++;
  accountListeners.forEach((listener) => listener(session));
}

export async function clearStoredBobAccess(expectedToken?: string) {
  const before = revision;
  if (expectedToken && (await AsyncStorage.getItem(TOKEN_KEY) !== expectedToken || before !== revision)) return;
  await AsyncStorage.removeItem(TOKEN_KEY);
  if (before === revision) announce(null);
}

export async function readStoredBobAccess(refreshRenewal = false): Promise<BobAccess | null> {
  const before = revision;
  const token = await AsyncStorage.getItem(TOKEN_KEY);
  if (!token || before !== revision) return null;
  try {
    const data = await apiRequest<AccountResponse>('/api/v2/account', {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (before !== revision) return null;
    const current = profile(data, token);
    if (!refreshRenewal || current.subscribed || !Array.isArray(data.renewable_stores) ||
        !data.renewable_stores.some((platform) => platform === Platform.OS)) return current;
    const renewed = await refreshLinkedSubscription(token, before);
    return before === revision ? renewed ?? current : null;
  } catch (error) {
    if ((error as { status?: number }).status !== 401) throw error;
    if (before === revision) await clearStoredBobAccess(token);
    return null;
  }
}

function postJson(data: object): RequestInit {
  return { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) };
}

async function signIn(path: string, body: object) {
  const data = await apiRequest<AccountResponse & { access_token: string }>(path, postJson(body));
  const session = profile(data, data.access_token);
  await AsyncStorage.setItem(TOKEN_KEY, session.accessToken);
  announce(session);
  return session;
}

export function registerEmail(email: string, password: string) {
  return signIn('/api/v2/auth/email/register', { email, password });
}

export function loginEmail(email: string, password: string) {
  return signIn('/api/v2/auth/email/login', { email, password });
}

export async function phoneLoginAvailable(): Promise<boolean> {
  if (process.env.EXPO_PUBLIC_ENABLE_PHONE_AUTH !== 'true') return false;
  try {
    const providers = await apiRequest<{ phone?: boolean }>('/api/v2/auth/providers', {}, 6000);
    return providers.phone === true;
  } catch {
    return false;
  }
}

export async function startPhoneLogin(phone: string) {
  await apiRequest('/api/v2/auth/phone/start', postJson({ phone }));
}

export function verifyPhoneLogin(phone: string, code: string) {
  return signIn('/api/v2/auth/phone/verify', { phone, code });
}

export async function deleteAccount() {
  const token = await AsyncStorage.getItem(TOKEN_KEY);
  if (!token) throw new Error('Please sign in to delete your account.');
  try {
    await apiRequest('/api/v2/account', { method: 'DELETE', headers: { Authorization: `Bearer ${token}` } });
  } catch (error) {
    if ((error as { status?: number }).status === 401) await clearStoredBobAccess(token);
    throw error;
  }
  await clearStoredBobAccess(token);
}

type Store = typeof import('expo-iap');
type StorePlatform = 'ios' | 'android';

async function connectStore() {
  const platform = Platform.OS;
  if (platform !== 'ios' && platform !== 'android') {
    throw new Error('Subscriptions are available in the iOS and Android apps.');
  }
  try {
    const store = await import('expo-iap');
    if (await store.initConnection()) return { store, platform } as const;
  } catch { /* A web or Expo Go build may not have the native store module. */ }
  throw new Error('The store is unavailable. Check your store account and try again.');
}

async function monthlyPlan(store: Store, platform: StorePlatform) {
  const providers = await apiRequest<{ ios_purchases?: boolean; android_purchases?: boolean }>('/api/v2/auth/providers');
  if (providers[`${platform}_purchases`] !== true) {
    throw new Error('New subscriptions are paused. You can still restore an existing purchase.');
  }
  const items = await store.fetchProducts({ skus: [BOB_PRODUCT_ID], type: 'subs' });
  const product = items?.find((item) => item.id === BOB_PRODUCT_ID && item.platform === platform);
  if (product?.type === 'subs') {
    if (product.platform === 'ios' && product.displayPrice &&
        (!product.subscriptionPeriodUnitIOS || product.subscriptionPeriodUnitIOS === 'month') &&
        (!product.subscriptionPeriodNumberIOS || product.subscriptionPeriodNumberIOS === '1')) {
      return { price: product.displayPrice, offerToken: undefined };
    }
    if (product.platform === 'android') {
      // Never select a trial, annual plan or installment commitment as the monthly base price.
      for (const offer of product.subscriptionOffers ?? []) {
        const phases = offer.pricingPhasesAndroid?.pricingPhaseList;
        if (!offer.offerTokenAndroid || offer.installmentPlanDetailsAndroid || phases?.length !== 1) continue;
        const [phase] = phases;
        if (phase.billingPeriod === 'P1M' && phase.recurrenceMode === 1 && phase.formattedPrice) {
          return { price: phase.formattedPrice, offerToken: offer.offerTokenAndroid };
        }
      }
    }
  }
  throw new Error('The monthly plan is currently unavailable in your store.');
}

export async function fetchBobPrice(): Promise<string> {
  const { store, platform } = await connectStore();
  return (await monthlyPlan(store, platform)).price;
}

const accountChanged = 'Your Bob account changed. Sign in to the original account and restore purchases.';
async function checkSession(token: string) {
  if (await AsyncStorage.getItem(TOKEN_KEY) !== token) throw new Error(accountChanged);
}

// One passive check per account at a time. A manual restore always bypasses this cooldown.
let renewalCheck: { revision: number; until: number; inFlight?: Promise<BobAccess | null> } | undefined;

async function refreshLinkedSubscription(token: string, before: number) {
  if (buying) return null;
  if (renewalCheck?.revision === before) {
    if (renewalCheck.inFlight) return renewalCheck.inFlight;
    if (Date.now() < renewalCheck.until) return null;
  }
  const check = { revision: before, until: Date.now() + 5 * 60_000 };
  const inFlight = (async () => {
    try {
      const { store, platform } = await connectStore();
      // Do not call syncIOS, requestPurchase, or the endpoint that can bind new receipts.
      const purchases = await store.getAvailablePurchases({
        onlyIncludeActiveItemsIOS: true, alsoPublishToEventListenerIOS: false, includeSuspendedAndroid: false,
      });
      const matches = purchases.filter((p) => p.productId === BOB_PRODUCT_ID &&
        p.purchaseState === 'purchased' && p.purchaseToken &&
        !('isSuspendedAndroid' in p && p.isSuspendedAndroid));
      if (matches.length !== 1 || buying || before !== revision) return null;
      await checkSession(token);
      // Only the server can verify the signed renewal and its prior link to this user.
      const data = await apiRequest<AccountResponse>('/api/v2/bob/subscription/renew', {
        ...postJson({ platform, product_id: BOB_PRODUCT_ID, purchase_token: matches[0].purchaseToken }),
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      }, RECEIPT_TIMEOUT_MS);
      await checkSession(token);
      return data.subscribed === true ? profile(data, token) : null;
    } catch (error) {
      if ((error as { status?: number })?.status === 401) throw error;
      // A different store account, missing receipt or unavailable store requires explicit restore.
      return null;
    } finally {
      if (renewalCheck?.revision === before) renewalCheck = check;
    }
  })();
  renewalCheck = { ...check, inFlight };
  return inFlight;
}

async function verifyPurchase(store: Store, platform: StorePlatform, purchase: Purchase, token: string) {
  if (purchase.purchaseState === 'pending') {
    throw new Error('Payment is pending. After the store confirms it, choose Restore purchases.');
  }
  if (purchase.purchaseState !== 'purchased' || !purchase.purchaseToken || purchase.productId !== BOB_PRODUCT_ID ||
      ('isSuspendedAndroid' in purchase && purchase.isSuspendedAndroid)) {
    throw new Error('No active monthly subscription was found. Check your store account.');
  }
  await checkSession(token);
  const path = '/api/v2/bob/subscription';
  const body = { platform, product_id: BOB_PRODUCT_ID, purchase_token: purchase.purchaseToken };
  let data: AccountResponse;
  try {
    data = await apiRequest<AccountResponse>(path, {
      ...postJson(body),
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    }, RECEIPT_TIMEOUT_MS);
  } catch (error) {
    const status = (error as { status?: number }).status;
    if (status === 409) throw error;
    if (status === 401) {
      await clearStoredBobAccess(token);
      throw new Error('Sign in again, then restore your subscription.');
    }
    throw new Error('We couldn’t verify the subscription. If charged, use Restore purchases instead of paying again.');
  }
  const access = profile(data, token);
  if (!access.subscribed) throw new Error('The subscription is inactive. Check your store account.');
  if (platform !== 'android' || !('isAcknowledgedAndroid' in purchase && purchase.isAcknowledgedAndroid)) {
    try {
      await store.finishTransaction({ purchase, isConsumable: false });
    } catch {
      throw new Error('The store did not confirm the purchase. Choose Restore purchases to retry.');
    }
  }
  await checkSession(token);
  return access;
}

function checkout(store: Store, offerToken?: string): Promise<Purchase> {
  return new Promise((resolve, reject) => {
    let updated: { remove(): void } | undefined;
    let failed: { remove(): void } | undefined;
    let done = false;
    const timer = setTimeout(() => stop(new Error('Checkout timed out. If charged, use Restore purchases.')), 180000);
    function stop(result: Error | Purchase) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      updated?.remove();
      failed?.remove();
      if (result instanceof Error) reject(result);
      else resolve(result);
    }
    function received(event: Purchase) {
      if (event.productId === BOB_PRODUCT_ID) stop(event);
    }
    function failedPurchase(error: unknown) {
      const code = (error as { code?: string })?.code;
      if (code === 'user-cancelled') stop(new Error('Purchase cancelled.'));
      else if (code === 'already-owned') stop(new Error('You already own this plan. Choose Restore purchases.'));
      else stop(new Error('Checkout could not be completed. Check your store account and try again.'));
    }
    try {
      updated = store.purchaseUpdatedListener(received);
      failed = store.purchaseErrorListener(failedPurchase);
      store.requestPurchase({
        request: {
          apple: { sku: BOB_PRODUCT_ID },
          google: {
            skus: [BOB_PRODUCT_ID],
            subscriptionOffers: offerToken ? [{ sku: BOB_PRODUCT_ID, offerToken }] : [],
          },
        },
        type: 'subs',
      }).then((result) => {
        // Some clients return the purchase directly in addition to sending an event.
        if (Array.isArray(result)) result.forEach(received);
        else if (result) received(result);
      }).catch(failedPurchase);
    } catch (error) {
      failedPurchase(error);
    }
  });
}

let buying = false;
async function storeAction(restore: boolean, expectedPrice?: string) {
  if (buying) throw new Error('A store request is already in progress.');
  buying = true;
  try {
    const access = await readStoredBobAccess();
    if (!access) throw new Error('Sign in before managing your subscription.');
    if (!restore && access.subscribed) return access;
    const { store, platform } = await connectStore();
    const token = access.accessToken;
    if (restore) {
      if (platform === 'ios') await store.syncIOS();
      const purchases = await store.getAvailablePurchases({ onlyIncludeActiveItemsIOS: true, includeSuspendedAndroid: false });
      const match = purchases.filter((p) => p.productId === BOB_PRODUCT_ID && p.purchaseState === 'purchased' && p.purchaseToken)
        .sort((a, b) => b.transactionDate - a.transactionDate)[0];
      if (!match) throw new Error('No active Bob subscription was found for this store account.');
      return await verifyPurchase(store, platform, match, token);
    }
    const { offerToken, price } = await monthlyPlan(store, platform);
    if (expectedPrice !== undefined && expectedPrice !== price) {
      throw new Error('The store price changed. Refresh the plan to review the new price.');
    }
    await checkSession(token);
    return await verifyPurchase(store, platform, await checkout(store, offerToken), token);
  } finally {
    buying = false;
  }
}

export function purchaseBob(expectedPrice?: string): Promise<BobAccess> {
  return storeAction(false, expectedPrice);
}

export function restoreBob(): Promise<BobAccess> {
  return storeAction(true);
}
