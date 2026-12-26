// Run with node --test modules/bob-speech/speech.test.cjs from mobile.
// Drive the production hook with a fake native bridge and no network APIs.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const read = file => fs.readFileSync(path.resolve(__dirname, file), 'utf8');
const js = ts.transpileModule(read('../../src/lib/useOnDeviceSpeech.ts'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText;

function screen({ os = 'ios', available = true, granted = true, disabled = false, installed = true } = {}) {
  const state = { starts: [], stops: [], cancels: [], drafts: [], errors: [], timers: new Map() };
  const native = {
    available: async () => available,
    authorize: async () => granted,
    start: async id => state.starts.push(id),
    stop: async id => state.stops.push(id),
    cancel: async id => state.cancels.push(id),
    addListener(name, fn) {
      assert.equal(name, 'onSpeech');
      state.emit = fn;
      return { remove: () => { state.emit = undefined; } };
    },
  };
  const stubs = {
    react: {
      useState: value => [value, next => { state.phase = next; }],
      useCallback: fn => fn,
      useEffect: fn => fn(),
      useRef: current => ({ current }),
    },
    expo: { requireOptionalNativeModule: name => installed && name === 'BobSpeech' ? native : null },
    'expo-router': { useFocusEffect: fn => { state.blur = fn(); } },
    'react-native': {
      Platform: { OS: os },
      AppState: { addEventListener: (_, fn) => { state.appState = fn; return { remove() {} }; } },
      PermissionsAndroid: {
        PERMISSIONS: { RECORD_AUDIO: 'mic' },
        RESULTS: { GRANTED: 'granted' },
        check: async () => false,
        request: async () => granted ? 'granted' : 'denied',
      },
    },
  };
  const exports = {};
  vm.runInNewContext(js, {
    exports,
    require(name) { assert.ok(name in stubs); return stubs[name]; },
    setTimeout(fn, delay) { state.timers.set(delay, fn); return delay; },
    clearTimeout(delay) { state.timers.delete(delay); },
  });
  state.hook = exports.useOnDeviceSpeech({
    disabled, onText: text => state.drafts.push(text), onError: error => { if (error) state.errors.push(error); }
  });
  return state;
}

for (const os of ['ios', 'android']) {
  test(os + ' delivers one editable text result, ignores duplicate presses and stale events', async () => {
    const s = screen({ os });
    await s.hook.handlePressIn();
    await s.hook.handlePressIn();
    assert.equal(s.starts.length, 1);
    const [id] = s.starts;
    const callback = s.emit;
    callback({ id, kind: 'ready' });
    assert.equal(s.phase, 'recording');
    s.hook.handlePressOut();
    s.hook.handlePressOut();
    assert.deepEqual(s.stops, [id]);
    assert.equal(s.phase, 'finishing');
    callback({ id: 'other', kind: 'result', text: 'other session' });
    callback({ id, kind: 'result', text: '  something dry  ' });
    callback({ id, kind: 'result', text: 'duplicate' });
    assert.deepEqual(s.drafts, ['something dry']);
    assert.equal(s.hook.micSessionBusy.current, false);
    assert.equal(s.timers.size, 0);
    assert.equal(s.emit, undefined);
  });

  test(os + ' denied microphone permission falls back to typing', async () => {
    const s = screen({ os, granted: false });
    await s.hook.handlePressIn();
    assert.deepEqual(s.starts, []);
    assert.match(s.errors[0], /type instead/);
    assert.equal(s.timers.size, 0);
  });
}

test('web, unsupported languages and old builds do not call a recognizer', async () => {
  for (const config of [{ os: 'web' }, { available: false }, { installed: false }]) {
    const s = screen(config);
    await s.hook.handlePressIn();
    assert.deepEqual(s.starts, []);
    assert.match(s.errors[0], /unavailable/);
  }
});

test('permission interrupted by release or unmount cannot start a recording', async () => {
  for (const interrupt of [s => s.hook.handlePressOut(), s => s.blur()]) {
    const s = screen();
    const started = s.hook.handlePressIn();
    interrupt(s);
    await started;
    assert.deepEqual(s.starts, []);
    assert.equal(s.timers.size, 0);
    assert.equal(s.hook.micSessionBusy.current, false);
  }
});

test('disabling, background, user exit, and missing native responses leave no running session', async () => {
  const blocked = screen({ disabled: true });
  await blocked.hook.handlePressIn();
  assert.deepEqual(blocked.starts, []);
  for (const cancel of [s => s.appState('background'), s => s.blur(), s => s.timers.get(8000)()]) {
    const s = screen();
    await s.hook.handlePressIn();
    const callback = s.emit;
    cancel(s);
    callback({ id: s.starts[0], kind: 'result', text: 'stale' });
    assert.deepEqual(s.drafts, []);
    assert.deepEqual(s.cancels, s.starts);
    assert.equal(s.timers.size, 0);
  }
});

test('native platforms enforce local capability before enabling recognition', () => {
  const ios = read('ios/BobSpeechModule.swift');
  assert.match(ios, /local\.supportsOnDeviceRecognition/);
  assert.match(ios, /requiresOnDeviceRecognition\s*=\s*true/);
  const android = read('android/src/main/java/expo/modules/bobspeech/BobSpeechModule.kt');
  assert.match(android, /isOnDeviceRecognitionAvailable\(/);
  assert.match(android, /createOnDeviceSpeechRecognizer\(/);
  assert.doesNotMatch(android, /\.createSpeechRecognizer\(|triggerModelDownload\(/);
  assert.doesNotMatch(ios + android + js, /URLSession|HttpURLConnection|fetch\(|\/transcribe|FormData/);
});
