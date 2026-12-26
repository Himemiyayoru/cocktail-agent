import { useCallback, useEffect, useRef, useState } from 'react';
import { AppState, PermissionsAndroid, Platform } from 'react-native';
import { useFocusEffect } from 'expo-router';
import { requireOptionalNativeModule } from 'expo';

type SpeechEvent = { id: string; kind: string; text?: string };
interface SpeechModule {
  addListener(name: 'onSpeech', handler: (event: SpeechEvent) => void): { remove(): void };
  available(): Promise<boolean>;
  authorize(): Promise<boolean>; // iOS only
  start(id: string): Promise<void>;
  stop(id: string): Promise<void>;
  cancel(id: string): Promise<void>;
}

const speech = Platform.OS === 'ios' || Platform.OS === 'android'
  ? requireOptionalNativeModule<SpeechModule>('BobSpeech')
  : null;

const messages: Record<string, string> = {
  unavailable: 'On-device dictation is unavailable for this device or language. Please type instead.',
  denied: 'Allow microphone and speech access in Settings, or type instead.',
  empty: 'No speech detected. Hold to try again or type instead.',
  timeout: 'Dictation timed out. Try a shorter phrase or type instead.',
  failed: 'On-device dictation could not finish. Try again or type instead.',
};

type Options = {
  disabled: boolean;
  onText: (text: string) => void;
  onError: (message: string | null) => void;
};
type Phase = 'idle' | 'permission' | 'starting' | 'recording' | 'finishing';
type Session = {
  id: string;
  phase: Phase;
  released: boolean;
  timer?: ReturnType<typeof setTimeout>;
  listener?: { remove(): void };
};
let nextId = 0;

async function authorize(module: SpeechModule) {
  if (Platform.OS === 'ios') return module.authorize();
  const permission = PermissionsAndroid.PERMISSIONS.RECORD_AUDIO;
  if (await PermissionsAndroid.check(permission)) return true;
  return await PermissionsAndroid.request(permission) === PermissionsAndroid.RESULTS.GRANTED;
}

/** Audio never crosses the native bridge. Only a completed draft is returned to the UI. */
export function useOnDeviceSpeech(options: Options) {
  const latest = useRef(options);
  latest.current = options;
  const active = useRef<Session | null>(null);
  const micSessionBusy = useRef(false);
  const [phase, setPhase] = useState<Phase>('idle');

  const cancelSpeech = useCallback(() => {
    const current = active.current;
    if (!current) return;
    active.current = null;
    clearTimeout(current.timer);
    current.listener?.remove();
    if (current.phase !== 'permission') speech?.cancel(current.id).catch(() => {});
    micSessionBusy.current = false;
    setPhase('idle');
  }, []);

  useFocusEffect(useCallback(() => {
    const subscription = AppState.addEventListener('change', state => {
      if (state === 'background') cancelSpeech();
    });
    return () => { subscription.remove(); cancelSpeech(); };
  }, [cancelSpeech]));
  useEffect(() => { if (options.disabled) cancelSpeech(); }, [options.disabled, cancelSpeech]);

  function fail(current: Session, code: string) {
    if (active.current !== current) return;
    cancelSpeech();
    latest.current.onError(messages[code] ?? messages.failed);
  }

  async function handlePressIn() {
    if (active.current || latest.current.disabled) return;
    if (!speech) { latest.current.onError(messages.unavailable); return; }
    latest.current.onError(null);
    const current: Session = { id: String(++nextId), phase: 'permission', released: false };
    active.current = current;
    micSessionBusy.current = true;
    setPhase('permission');
    current.timer = setTimeout(() => fail(current, 'timeout'), 60_000);
    try {
      if (!await speech.available()) return fail(current, 'unavailable');
      if (active.current !== current) return;
      if (!await authorize(speech)) return fail(current, 'denied');
      if (active.current !== current) return;
      // A system permission prompt can interrupt the first press. Never start after release.
      if (current.released || latest.current.disabled) return cancelSpeech();
      clearTimeout(current.timer);
      current.phase = 'starting';
      setPhase('starting');
      current.timer = setTimeout(() => fail(current, 'timeout'), 8_000);
      current.listener = speech.addListener('onSpeech', event => {
        if (active.current !== current || event.id !== current.id) return;
        if (event.kind === 'ready') {
          if (current.phase !== 'starting') return;
          clearTimeout(current.timer);
          current.phase = 'recording';
          setPhase('recording');
          current.timer = setTimeout(() => handlePressOut(), 50_000);
          return;
        }
        if (event.kind !== 'result') return fail(current, event.kind);
        const text = event.text?.trim();
        if (!text) return fail(current, 'empty');
        cancelSpeech();
        latest.current.onText(text);
      });
      await speech.start(current.id);
    } catch {
      fail(current, 'failed');
    }
  }

  function handlePressOut() {
    const current = active.current;
    if (!current || current.released) return;
    current.released = true;
    if (current.phase === 'permission') return;
    if (current.phase === 'starting') { cancelSpeech(); return; }
    clearTimeout(current.timer);
    current.phase = 'finishing';
    setPhase('finishing');
    current.timer = setTimeout(() => fail(current, 'timeout'), 7_000);
    speech?.stop(current.id).catch(() => fail(current, 'failed'));
  }

  return {
    handlePressIn, handlePressOut, cancelSpeech, micSessionBusy,
    isMicBusy: phase !== 'idle',
    isRecording: phase === 'recording',
    isTranscribing: phase === 'finishing',
  };
}
