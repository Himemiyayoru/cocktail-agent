import AsyncStorage from '@react-native-async-storage/async-storage';
import { Platform } from 'react-native';
import { apiRequest } from './api';

export const BOB_PRODUCT_ID = 'bob_monthly';
export const BOB_MONTHLY_PRICE = '$4.99';
const TOKEN_KEY = '@bob_account_token';
const accountListeners = new Set<(value: BobAccess | null) => void>();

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

function profile(data: { subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }, token: string): BobAccess {
  return {
    accessToken: token,
    subscribed: Boolean(data.subscribed),
    freeChatsRemaining: data.free_chats_remaining ?? 0,
    freeChatsTotal: data.free_chats_total ?? 3,
  };
}

export async function clearStoredBobAccess() {
  await AsyncStorage.removeItem(TOKEN_KEY);
  accountListeners.forEach((listener) => listener(null));
}

export async function readStoredBobAccess(): Promise<BobAccess | null> {
  const token = await AsyncStorage.getItem(TOKEN_KEY);
  if (!token) return null;
  try {
    const data = await apiRequest<{ subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>(
      '/api/v2/account',
      { headers: { Authorization: `Bearer ${token}` } },
    );
    return profile(data, token);
  } catch (error) {
    const status = (error as { status?: number }).status;
    if (status === 401 || status === 402) await clearStoredBobAccess();
    return null;
  }
}

async function activateOnServer(platform: 'ios' | 'android', purchaseToken: string) {
  const token = await AsyncStorage.getItem(TOKEN_KEY);
  if (!token) throw new Error('Sign in before subscribing.');
  const data = await apiRequest<{ subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>(
    '/api/v2/bob/subscription',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ platform, product_id: BOB_PRODUCT_ID, purchase_token: purchaseToken }),
    },
  );
  return profile(data, token);
}

type StorePurchase = { purchaseToken?: string | null; productId?: string };

async function confirmPurchase(platform: 'ios' | 'android', purchase: StorePurchase, finish: (purchase: StorePurchase) => Promise<unknown>) {
  if (!purchase.purchaseToken) throw new Error('The store did not return a receipt.');
  const access = await activateOnServer(platform, purchase.purchaseToken);
  await finish(purchase);
  return access;
}

export async function purchaseBob(): Promise<BobAccess> {
  if (Platform.OS !== 'ios' && Platform.OS !== 'android') {
    throw new Error('Subscriptions are available in the iOS and Android apps.');
  }
  const platform = Platform.OS;
  const iap = await import('expo-iap');
  await iap.initConnection();
  const products = await iap.fetchProducts({ skus: [BOB_PRODUCT_ID], type: 'subs' });
  const product = (products || []).find((item) => item.id === BOB_PRODUCT_ID);
  const offers = product && 'subscriptionOffers' in product ? product.subscriptionOffers : undefined;
  const offerToken = offers?.find((offer) => offer.offerTokenAndroid)?.offerTokenAndroid;
  if (platform === 'android' && !offerToken) {
    throw new Error('The monthly plan is not available from the store yet.');
  }
  const purchase = await new Promise<StorePurchase>((resolve, reject) => {
    const updated = iap.purchaseUpdatedListener((event) => {
      if (event.productId !== BOB_PRODUCT_ID) return;
      updated.remove();
      failed.remove();
      resolve(event);
    });
    const failed = iap.purchaseErrorListener((error) => {
      updated.remove();
      failed.remove();
      reject(new Error(error.message || 'The subscription could not be completed.'));
    });
    iap.requestPurchase({
      request: {
        apple: { sku: BOB_PRODUCT_ID },
        google: {
          skus: [BOB_PRODUCT_ID],
          subscriptionOffers: offerToken ? [{ sku: BOB_PRODUCT_ID, offerToken }] : [],
        },
      },
      type: 'subs',
    }).catch((error) => {
      updated.remove();
      failed.remove();
      reject(error instanceof Error ? error : new Error('The subscription could not be completed.'));
    });
  });
  return confirmPurchase(platform, purchase, (item) => iap.finishTransaction({ purchase: item as never, isConsumable: false }));
}

async function saveSession(token: string, data: { subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }) {
  await AsyncStorage.setItem(TOKEN_KEY, token);
  const next = profile(data, token);
  accountListeners.forEach((listener) => listener(next));
  return next;
}

export async function registerEmail(email: string, password: string) {
  const data = await apiRequest<{ access_token: string; subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>('/api/v2/auth/email/register', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  return saveSession(data.access_token, data);
}

export async function loginEmail(email: string, password: string) {
  const data = await apiRequest<{ access_token: string; subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>('/api/v2/auth/email/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  return saveSession(data.access_token, data);
}

export async function startPhoneLogin(phone: string) {
  await apiRequest('/api/v2/auth/phone/start', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ phone }),
  });
}

export async function verifyPhoneLogin(phone: string, code: string) {
  const data = await apiRequest<{ access_token: string; subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>('/api/v2/auth/phone/verify', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ phone, code }),
  });
  return saveSession(data.access_token, data);
}

export async function loginWithGoogle(idToken: string) {
  const data = await apiRequest<{ access_token: string; subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>('/api/v2/auth/google', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id_token: idToken }),
  });
  return saveSession(data.access_token, data);
}

export async function loginWithApple(identityToken: string) {
  const data = await apiRequest<{ access_token: string; subscribed?: boolean; free_chats_remaining?: number; free_chats_total?: number }>('/api/v2/auth/apple', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ identity_token: identityToken }),
  });
  return saveSession(data.access_token, data);
}

export async function deleteAccount() {
  const token = await AsyncStorage.getItem(TOKEN_KEY);
  if (!token) return;
  await apiRequest('/api/v2/account', { method: 'DELETE', headers: { Authorization: `Bearer ${token}` } });
  await clearStoredBobAccess();
}

export async function restoreBob(): Promise<BobAccess> {
  if (Platform.OS !== 'ios' && Platform.OS !== 'android') {
    throw new Error('Subscriptions are available in the iOS and Android apps.');
  }
  const platform = Platform.OS;
  const iap = await import('expo-iap');
  await iap.initConnection();
  const purchases = await iap.getAvailablePurchases();
  const purchase = purchases.find((item) => item.productId === BOB_PRODUCT_ID && item.purchaseToken);
  if (!purchase?.purchaseToken) throw new Error('No active Bob subscription was found for this store account.');
  return confirmPurchase(platform, purchase, (item) => iap.finishTransaction({ purchase: item as never, isConsumable: false }));
}
