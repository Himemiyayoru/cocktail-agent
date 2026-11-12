import { useState } from 'react';
import { View, Text, TextInput, TouchableOpacity, StyleSheet, Platform } from 'react-native';
import { useTheme } from '../context/ThemeContext';
import { loginEmail, registerEmail, startPhoneLogin, verifyPhoneLogin } from '../lib/subscription';

export default function LoginScreen() {
  const { colors } = useTheme();
  const [mode, setMode] = useState<'email' | 'phone'>('email');
  const [creating, setCreating] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [phone, setPhone] = useState('');
  const [code, setCode] = useState('');
  const [codeSent, setCodeSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submitEmail() {
    setBusy(true);
    setError(null);
    try {
      if (creating) await registerEmail(email.trim(), password);
      else await loginEmail(email.trim(), password);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Sign-in could not be completed.');
    } finally {
      setBusy(false);
    }
  }

  async function submitPhone() {
    setBusy(true);
    setError(null);
    try {
      if (!codeSent) {
        await startPhoneLogin(phone.trim());
        setCodeSent(true);
      } else {
        await verifyPhoneLogin(phone.trim(), code.trim());
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Phone sign-in could not be completed.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <View style={[styles.screen, { backgroundColor: colors.background }]}>
      <Text style={[styles.title, { color: colors.text }]}>Sign in</Text>
      <Text style={{ color: colors.subtext, fontSize: 16, lineHeight: 24 }}>
        Your Bob subscription and free chats stay with this account when you change phones.
      </Text>
      <View style={styles.row}>
        <TouchableOpacity onPress={() => setMode('email')}><Text style={{ color: mode === 'email' ? colors.text : colors.subtext, fontWeight: '700' }}>Email</Text></TouchableOpacity>
        <TouchableOpacity onPress={() => setMode('phone')}><Text style={{ color: mode === 'phone' ? colors.text : colors.subtext, fontWeight: '700' }}>Phone</Text></TouchableOpacity>
      </View>
      {mode === 'email' ? (
        <>
          <TextInput autoCapitalize="none" keyboardType="email-address" placeholder="Email" placeholderTextColor={colors.subtext} value={email} onChangeText={setEmail} style={[styles.input, { color: colors.text, borderColor: colors.border }]} />
          <TextInput secureTextEntry placeholder="Password" placeholderTextColor={colors.subtext} value={password} onChangeText={setPassword} style={[styles.input, { color: colors.text, borderColor: colors.border }]} />
          <TouchableOpacity disabled={busy} onPress={submitEmail} style={[styles.button, { backgroundColor: colors.text }]}>
            <Text style={{ color: colors.background, fontWeight: '800' }}>{creating ? 'Create account' : 'Sign in'}</Text>
          </TouchableOpacity>
          <TouchableOpacity onPress={() => setCreating((value) => !value)}>
            <Text style={{ color: colors.text }}>{creating ? 'Already have an account? Sign in' : 'New here? Create an account'}</Text>
          </TouchableOpacity>
        </>
      ) : (
        <>
          <TextInput autoCapitalize="none" keyboardType="phone-pad" placeholder="+1 555 0100" placeholderTextColor={colors.subtext} value={phone} onChangeText={setPhone} style={[styles.input, { color: colors.text, borderColor: colors.border }]} />
          {codeSent && <TextInput keyboardType="number-pad" placeholder="Code" placeholderTextColor={colors.subtext} value={code} onChangeText={setCode} style={[styles.input, { color: colors.text, borderColor: colors.border }]} />}
          <TouchableOpacity disabled={busy} onPress={submitPhone} style={[styles.button, { backgroundColor: colors.text }]}>
            <Text style={{ color: colors.background, fontWeight: '800' }}>{codeSent ? 'Verify code' : 'Send code'}</Text>
          </TouchableOpacity>
        </>
      )}
      <TouchableOpacity onPress={() => setError(Platform.OS === 'ios' ? 'Apple sign-in is ready in the App Store build after Apple sign-in is configured.' : 'Google sign-in is ready in the store build after the Google client ID is configured.')}>
        <Text style={{ color: colors.text, fontWeight: '700' }}>{Platform.OS === 'ios' ? 'Continue with Apple' : 'Continue with Google'}</Text>
      </TouchableOpacity>
      {error && <Text accessibilityRole="alert" style={{ color: colors.text }}>{error}</Text>}
    </View>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, justifyContent: 'center', padding: 24, gap: 14 },
  title: { fontSize: 32, fontWeight: '900' },
  row: { flexDirection: 'row', gap: 20 },
  input: { borderWidth: 1, borderRadius: 12, minHeight: 48, paddingHorizontal: 14, fontSize: 16 },
  button: { minHeight: 48, borderRadius: 14, alignItems: 'center', justifyContent: 'center' },
});
