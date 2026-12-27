const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

// Load the real client with in-memory native adapters, no network or store calls.
const source = fs.readFileSync(path.join(__dirname, '../src/lib/subscription.ts'), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function fixture(os = 'ios') {
  const profile = { subscribed: false, free_chats_remaining: 3, free_chats_total: 3 };
  const state = {
    token: 'session-1', profile, signedIn: true, checkoutEnabled: true, phoneReady: false,
    events: [], receipts: [], listeners: new Set(), products: [], storageWrites: 0,
    purchase: { productId: 'bob_monthly', purchaseState: 'purchased', purchaseToken: 'receipt', transactionDate: 10 },
  };
  const storage = {
    getItem: async () => state.token,
    setItem: async (_, value) => { state.token = value; state.storageWrites++; },
    removeItem: async () => { state.token = null; },
  };
  const apiRequest = async (route, options = {}, timeoutMs) => {
    if (route.endsWith('/auth/providers')) return { [os + '_purchases']: state.checkoutEnabled, phone: state.phoneReady };
    if (route.endsWith('/email/register') || route.endsWith('/email/login')) return { ...profile, access_token: state.nextToken };
    if (route.endsWith('/account')) {
      if (state.sessionError) throw state.sessionError;
      if (options.method === 'DELETE') state.signedIn = false;
      return state.profile;
    }
    state.verificationTimeout = timeoutMs;
    assert.ok(['/api/v2/bob/subscription', '/api/v2/bob/subscription/renew'].includes(route));
    state.events.push(route.endsWith('/renew') ? 'renew' : 'verify');
    state.receipts.push([options.headers.Authorization, JSON.parse(options.body)]);
    if (state.verifyError) throw state.verifyError;
    return { ...profile, subscribed: state.verificationGranted ?? true };
  };
  const listen = (handler) => {
    state.listeners.add(handler);
    return { remove: () => state.listeners.delete(handler) };
  };
  const store = {
    initConnection: async () => true,
    fetchProducts: async () => state.products,
    syncIOS: async () => { state.events.push('sync'); },
    getAvailablePurchases: async () => {
      state.queries = (state.queries || 0) + 1;
      if (state.onQuery) state.onQuery();
      return state.purchases ?? [state.purchase];
    },
    purchaseUpdatedListener: (fn) => { state.update = fn; return listen(fn); },
    purchaseErrorListener: (fn) => { state.fail = fn; return listen(fn); },
    requestPurchase: async (args) => {
      state.events.push('checkout');
      state.request = args;
      if (state.onCheckout) return state.onCheckout();
      state.update(state.purchase);
      return state.purchase;
    },
    finishTransaction: async () => { state.events.push('finish'); },
  };
  if (os === 'ios') {
    state.products = [{ platform: 'ios', type: 'subs', id: 'bob_monthly', displayPrice: '€4.99', subscriptionPeriodUnitIOS: 'month' }];
  }
  const imports = {
    'expo-iap': store, './api': { apiRequest, API_BASE: 'https://example.test' },
    'react-native': { Platform: { OS: os } },
    '@react-native-async-storage/async-storage': { __esModule: true, default: storage },
  };
  const client = {};
  const environment = { EXPO_PUBLIC_ENABLE_PHONE_AUTH: 'false' };
  new Function('require', 'exports', 'process', compiled)((id) => {
    assert.ok(imports[id], 'Unexpected dependency ' + id);
    return imports[id];
  }, client, { env: environment });
  return { client, state, environment };
}

test('login only stores a verified account response and announces logout', async () => {
  const { client, state } = fixture();
  const events = [];
  const stop = client.onAccountChange((session) => events.push(session?.accessToken || 'out'));
  await assert.rejects(client.loginEmail('example@example.com', 'example1'), /verify/);
  assert.equal(state.storageWrites, 0);
  state.nextToken = 'session-2';
  assert.equal((await client.registerEmail('example@example.com', 'example1')).freeChatsRemaining, 3);
  await client.clearStoredBobAccess('session-1');
  assert.equal(state.token, 'session-2');
  await client.deleteAccount();
  assert.equal(state.token, null);
  assert.deepEqual(events, ['session-2', 'out']);
  stop();
});

test('network failure keeps the session, invalid authentication clears it', async () => {
  const { client, state } = fixture();
  state.sessionError = new Error('offline');
  await assert.rejects(client.readStoredBobAccess(), /offline/);
  assert.equal(state.token, 'session-1');
  state.sessionError = { status: 401 };
  assert.equal(await client.readStoredBobAccess(), null);
  assert.equal(state.token, null);
});

test('phone option needs both client and server opt-in', async () => {
  const { client, state, environment } = fixture();
  state.phoneReady = true;
  assert.equal(await client.phoneLoginAvailable(), false);
  environment.EXPO_PUBLIC_ENABLE_PHONE_AUTH = 'true';
  assert.equal(await client.phoneLoginAvailable(), true);
  state.phoneReady = false;
  assert.equal(await client.phoneLoginAvailable(), false);
});

test('iOS handles duplicate callback and resolved purchase once and finishes after verification', async () => {
  const { client, state } = fixture();
  assert.equal(await client.fetchBobPrice(), '€4.99');
  assert.equal((await client.purchaseBob('€4.99')).subscribed, true);
  assert.equal(state.verificationTimeout, 80000);
  assert.deepEqual(state.events, ['checkout', 'verify', 'finish']);
  assert.equal(state.listeners.size, 0);
  assert.deepEqual(state.receipts, [['Bearer session-1', { platform: 'ios', product_id: 'bob_monthly', purchase_token: 'receipt' }]]);
});

test('checkout is blocked if disabled, price changed or already subscribed, restore still works', async () => {
  const { client, state } = fixture();
  await assert.rejects(client.purchaseBob('$4.99'), /price changed/);
  state.checkoutEnabled = false;
  await assert.rejects(client.fetchBobPrice(), /paused/);
  await assert.rejects(client.purchaseBob(), /paused/);
  state.profile.subscribed = true;
  assert.equal((await client.purchaseBob()).subscribed, true);
  assert.deepEqual(state.events, []);
  assert.equal((await client.restoreBob()).subscribed, true);
  assert.deepEqual(state.events, ['sync', 'verify', 'finish']);
});

test('Android chooses a recurring monthly base plan and skips duplicate acknowledgement', async () => {
  const { client, state } = fixture('android');
  function offer(token, period, price) {
    return { offerTokenAndroid: token, pricingPhasesAndroid: {
      pricingPhaseList: [{ billingPeriod: period, formattedPrice: price, recurrenceMode: 1 }],
    } };
  }
  state.products = [{ platform: 'android', id: 'bob_monthly', type: 'subs',
    subscriptionOffers: [offer('wrong', 'P1Y', '$40'), offer('monthly', 'P1M', '¥680')] }];
  assert.equal(await client.fetchBobPrice(), '¥680');
  assert.equal((await client.purchaseBob()).subscribed, true);
  assert.equal(state.request.request.google.subscriptionOffers[0].offerToken, 'monthly');
  state.purchase.isAcknowledgedAndroid = true;
  await client.restoreBob();
  assert.deepEqual(state.events, ['checkout', 'verify', 'finish', 'verify']);
});

test('pending payments, account changes and user cancellations do not grant access', async () => {
  const { client, state } = fixture();
  state.purchase.purchaseState = 'pending';
  await assert.rejects(client.purchaseBob(), /pending/);
  state.purchase.purchaseState = 'purchased';
  state.onCheckout = () => { state.token = 'session-2'; return [state.purchase]; };
  await assert.rejects(client.purchaseBob(), /account changed/);
  state.onCheckout = () => state.fail({ code: 'user-cancelled' });
  await assert.rejects(client.purchaseBob(), /cancelled/);
  assert.deepEqual(state.events, ['checkout', 'checkout', 'checkout']);
  assert.equal(state.listeners.size, 0);
});

test('receipt rejected by server cannot be acknowledged or linked to another account', async () => {
  const { client, state } = fixture();
  state.verifyError = Object.assign(new Error('already linked'), { status: 409 });
  await assert.rejects(client.purchaseBob(), /already linked/);
  state.verifyError = { status: 503 };
  await assert.rejects(client.restoreBob(), /Restore purchases/);
  assert.deepEqual(state.events, ['checkout', 'verify', 'sync', 'verify']);
});

test('renewal runs only on request for expired, previously linked accounts on this platform', async () => {
  const { client, state } = fixture();
  await client.readStoredBobAccess(true);
  state.profile.renewable_stores = ['android'];
  await client.readStoredBobAccess(true);
  state.profile.renewable_stores = ['ios'];
  await client.readStoredBobAccess();
  state.profile.subscribed = true;
  await client.readStoredBobAccess(true);
  assert.equal(state.queries, undefined);
  state.profile.subscribed = false;
  const [a, b] = await Promise.all([client.readStoredBobAccess(true), client.readStoredBobAccess(true)]);
  assert.equal(a.subscribed, true);
  assert.equal(b.subscribed, true);
  assert.deepEqual(state.events, ['renew']);
  assert.equal(state.queries, 1);
  assert.equal(state.verificationTimeout, 80000);
  assert.deepEqual(state.receipts, [['Bearer session-1', { platform: 'ios', product_id: 'bob_monthly', purchase_token: 'receipt' }]]);
});

test('ambiguous, missing or pending renewal receipts cannot trigger auto-link or checkout', async () => {
  for (const kind of ['pending', 'ambiguous', 'missing', 'suspended', 'changed']) {
    const { client, state } = fixture('android');
    state.profile.renewable_stores = ['android'];
    if (kind === 'pending') state.purchase.purchaseState = 'pending';
    if (kind === 'ambiguous') state.purchases = [state.purchase, { ...state.purchase, purchaseToken: 'other' }];
    if (kind === 'missing') state.purchases = [];
    if (kind === 'suspended') state.purchase.isSuspendedAndroid = true;
    if (kind === 'changed') state.onQuery = () => { state.token = 'session-2'; };
    assert.equal((await client.readStoredBobAccess(true)).subscribed, false);
    assert.deepEqual(state.events, []);
  }
});

test('unverified renewals stay locked, throttled, and never fall back to binding a receipt', async () => {
  for (const status of [409, 503, 402, 0]) {
    const { client, state } = fixture('android');
    state.profile.renewable_stores = ['android'];
    if (status) state.verifyError = { status };
    else state.verificationGranted = false;
    assert.equal((await client.readStoredBobAccess(true)).subscribed, false);
    assert.equal((await client.readStoredBobAccess(true)).subscribed, false);
    assert.equal(state.queries, 1);
    assert.deepEqual(state.events, ['renew']);
    assert.equal(state.token, 'session-1');
  }
});
