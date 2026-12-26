import { useEffect, useRef, useState } from 'react';
import {
  ActivityIndicator, KeyboardAvoidingView, Linking, Platform, ScrollView, StyleSheet,
  Text, TextInput, TouchableOpacity, View,
} from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useTheme } from '../context/ThemeContext';
import {
  BOB_PRIVACY_URL, BOB_TERMS_URL, loginEmail, phoneLoginAvailable, registerEmail,
  startPhoneLogin, verifyPhoneLogin,
} from '../lib/subscription';

export default function LoginScreen() {
  const { colors, isDark } = useTheme();
  const [phoneEnabled, setPhoneEnabled] = useState(false);
  const [mode, setMode] = useState<'email' | 'phone'>('email');
  const [creating, setCreating] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmation, setConfirmation] = useState('');
  const [phone, setPhone] = useState('');
  const [code, setCode] = useState('');
  const [codeSent, setCodeSent] = useState(false);
  const submitting = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const isPhone = mode === 'phone';
  const title = creating ? 'Create account' : 'Sign in';
  const action = isPhone ? (codeSent ? 'Verify code' : 'Send code') : title;
  const fieldStyle = [styles.input, { color: colors.text, borderColor: colors.border, backgroundColor: colors.card }];

  useEffect(() => {
    let active = true;
    phoneLoginAvailable().then((available) => { if (active) setPhoneEnabled(available); });
    return () => { active = false; };
  }, []);

  function resetForm() {
    setError(null);
    setPassword('');
    setConfirmation('');
    setCode('');
    setCodeSent(false);
  }

  async function submit() {
    if (submitting.current) return;
    const number = phone.replace(/[\s()-]/g, '');
    if (isPhone) {
      if (!phoneEnabled || !/^\+[1-9]\d{7,14}$/.test(number)) return setError('Include your country code, starting with +.');
      if (codeSent && !/^\d{6}$/.test(code.trim())) return setError('Enter the six digits in your text message.');
    } else {
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.trim())) return setError('Enter a valid email address.');
      if (!password) return setError('Enter your password.');
      if (creating && password.length < 8) return setError('Use at least eight characters for your password.');
      if (creating && password !== confirmation) return setError('The two passwords don’t match.');
    }

    submitting.current = true;
    setBusy(true);
    setError(null);
    try {
      if (isPhone) {
        if (codeSent) await verifyPhoneLogin(number, code.trim());
        else { await startPhoneLogin(number); setCodeSent(true); }
      } else if (creating) {
        await registerEmail(email.trim(), password);
      } else {
        await loginEmail(email.trim(), password);
      }
    } catch (err) {
      setError((err as { status?: number })?.status === 404
        ? 'Account services are currently unavailable. Please try again later.'
        : err instanceof Error ? err.message : 'Sign-in could not be completed. Please try again.');
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  const openPolicy = (url: string) => Linking.openURL(url).catch(() => setError('Couldn’t open this link. Please try again.'));

  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
      <KeyboardAvoidingView style={{ flex: 1 }} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
        <ScrollView contentContainerStyle={styles.screen} keyboardShouldPersistTaps="handled" keyboardDismissMode="on-drag">
          <View style={styles.form}>
            <Text style={{ color: colors.primary, fontWeight: '800', letterSpacing: 2, fontSize: 12 }}>BOB’S SPECIAL BLEND</Text>
            <Text accessibilityRole="header" style={[styles.title, { color: colors.text }]}>{title}</Text>
            <Text style={{ color: colors.subtext, fontSize: 16, lineHeight: 23 }}>
              {creating ? 'Get three free messages with Bob. No purchase required.' : 'Your free messages and subscription stay with your account when you change phones.'}
            </Text>
            {isPhone ? (
              <>
                <TextInput accessibilityLabel="Phone number with country code" editable={!busy && !codeSent}
                  autoComplete="tel" keyboardType="phone-pad" placeholder="+1 555 010 1234" placeholderTextColor={colors.subtext}
                  value={phone} onChangeText={setPhone} style={fieldStyle} maxLength={28} />
                {codeSent && (
                  <>
                    <TextInput accessibilityLabel="Verification code" editable={!busy} keyboardType="number-pad" autoComplete="one-time-code"
                      placeholder="6-digit code" placeholderTextColor={colors.subtext} value={code} onChangeText={setCode}
                      style={fieldStyle} maxLength={6} onSubmitEditing={submit} />
                    <TouchableOpacity accessibilityRole="button" disabled={busy} onPress={resetForm} style={styles.link}>
                      <Text style={{ color: colors.text }}>Change number or request a new code</Text>
                    </TouchableOpacity>
                  </>
                )}
              </>
            ) : (
              <>
                <TextInput accessibilityLabel="Email" editable={!busy} autoCapitalize="none" autoCorrect={false}
                  autoComplete="email" keyboardType="email-address" placeholder="Email" placeholderTextColor={colors.subtext}
                  value={email} onChangeText={setEmail} style={fieldStyle} maxLength={254} />
                <TextInput accessibilityLabel="Password" editable={!busy} secureTextEntry autoCapitalize="none" autoCorrect={false}
                  autoComplete={creating ? 'new-password' : 'current-password'} placeholder={creating ? 'Password (8+ characters)' : 'Password'}
                  placeholderTextColor={colors.subtext} value={password} onChangeText={setPassword} style={fieldStyle}
                  onSubmitEditing={creating ? undefined : submit} />
                {creating && <TextInput accessibilityLabel="Confirm password" editable={!busy} secureTextEntry autoComplete="new-password"
                  autoCapitalize="none" autoCorrect={false} placeholder="Confirm password" placeholderTextColor={colors.subtext}
                  value={confirmation} onChangeText={setConfirmation} style={fieldStyle} onSubmitEditing={submit} />}
              </>
            )}
            {error && <Text accessibilityRole="alert" style={{ color: isDark ? '#ffaaa3' : '#a92121' }}>{error}</Text>}
            <TouchableOpacity accessibilityRole="button" accessibilityLabel={action} disabled={busy} onPress={submit}
              style={[styles.button, { backgroundColor: colors.primary, opacity: busy ? 0.7 : 1 }]}>
              {busy ? <ActivityIndicator color={colors.background} /> : <Text style={{ color: colors.background, fontWeight: '800', fontSize: 16 }}>{action}</Text>}
            </TouchableOpacity>
            {!isPhone && <TouchableOpacity accessibilityRole="button" style={styles.link} disabled={busy}
              onPress={() => { resetForm(); setCreating(!creating); }}>
              <Text style={{ color: colors.text }}>{creating ? 'Already have an account? Sign in' : 'New here? Create an account'}</Text>
            </TouchableOpacity>}
            {phoneEnabled && <TouchableOpacity accessibilityRole="button" style={styles.link} disabled={busy}
              onPress={() => { resetForm(); setCreating(false); setMode(isPhone ? 'email' : 'phone'); }}>
              <Text style={{ color: colors.text }}>{isPhone ? 'Sign in by email' : 'Sign in by phone'}</Text>
            </TouchableOpacity>}
            <View style={styles.policies}>
              <TouchableOpacity accessibilityRole="link" onPress={() => openPolicy(BOB_PRIVACY_URL)} style={styles.link}>
                <Text style={{ color: colors.subtext }}>Privacy policy</Text>
              </TouchableOpacity>
              <TouchableOpacity accessibilityRole="link" onPress={() => openPolicy(BOB_TERMS_URL)} style={styles.link}>
                <Text style={{ color: colors.subtext }}>Terms of use</Text>
              </TouchableOpacity>
            </View>
          </View>
        </ScrollView>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flexGrow: 1, justifyContent: 'center', padding: 24 },
  form: { width: '100%', maxWidth: 440, alignSelf: 'center', gap: 14 },
  title: { fontSize: 32, fontWeight: '900' },
  input: { borderWidth: 1, borderRadius: 12, minHeight: 50, paddingHorizontal: 14, fontSize: 16 },
  button: { minHeight: 50, borderRadius: 14, alignItems: 'center', justifyContent: 'center' },
  link: { minHeight: 44, alignItems: 'center', justifyContent: 'center' },
  policies: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'center', columnGap: 24 },
});
