import { Stack, useRouter } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { ActivityIndicator, Text, TouchableOpacity, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { ThemeProvider, useTheme } from '../context/ThemeContext';
import * as SplashScreen from 'expo-splash-screen';
import { useCallback, useEffect, useState } from 'react';
import { StartupSplash } from '../components/StartupSplash';
import { onAccountChange, readStoredBobAccess } from '../lib/subscription';

void SplashScreen.preventAutoHideAsync().catch(() => {});

function RootLayoutNav() {
  const { isDark, colors, toggleTheme } = useTheme();
  const router = useRouter();
  const [status, setStatus] = useState<'checking' | 'signedIn' | 'signedOut' | 'offline'>('checking');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let current = true;
    const unsubscribe = onAccountChange((session) => {
      // A login or logout always wins over an older session check.
      current = false;
      setStatus(session ? 'signedIn' : 'signedOut');
    });
    readStoredBobAccess().then((session) => {
      if (current) setStatus(session ? 'signedIn' : 'signedOut');
    }).catch(() => {
      if (current) setStatus('offline');
    });
    return () => { current = false; unsubscribe(); };
  }, [attempt]);

  if (status === 'checking' || status === 'offline') {
    return (
      <View style={{ flex: 1, justifyContent: 'center', alignItems: 'center', padding: 28, gap: 18, backgroundColor: colors.background }}>
        {status === 'checking' ? <ActivityIndicator color={colors.primary} accessibilityLabel="Checking your account" /> : (
          <>
            <Text accessibilityRole="alert" style={{ fontSize: 17, color: colors.text, textAlign: 'center' }}>
              We couldn’t check your account. Check your connection and try again.
            </Text>
            <TouchableOpacity accessibilityRole="button" style={{ padding: 14 }} onPress={() => {
              setStatus('checking');
              setAttempt((count) => count + 1);
            }}>
              <Text style={{ color: colors.primary, fontSize: 18, fontWeight: '700' }}>Try again</Text>
            </TouchableOpacity>
          </>
        )}
      </View>
    );
  }

  const handleSafeBack = () => {
    if (router.canGoBack()) router.back();
    else router.replace('/(tabs)/library');
  };

  return (
    <>
      <Stack screenOptions={{ headerShown: false, contentStyle: { backgroundColor: colors.background } }}>
        <Stack.Protected guard={status === 'signedOut'} redirectTo="index">
          <Stack.Screen name="login" />
        </Stack.Protected>
        <Stack.Protected guard={status === 'signedIn'} redirectTo="login">
          <Stack.Screen name="index" />
          <Stack.Screen name="(tabs)" />
          <Stack.Screen name="category/[name]" />
          <Stack.Screen
            name="recipe/[id]"
            options={{
              presentation: 'modal',
              headerShown: true,
              headerTitle: 'Recipe Studio',
              headerStyle: { backgroundColor: colors.card },
              headerTintColor: colors.primary,
              headerRight: () => (
                <TouchableOpacity accessibilityRole="button" accessibilityLabel="Switch theme" onPress={toggleTheme} style={{ marginRight: 15 }}>
                  <Ionicons name={isDark ? 'sunny' : 'moon'} size={24} color={colors.primary} />
                </TouchableOpacity>
              ),
              headerLeft: () => (
                <TouchableOpacity accessibilityRole="button" accessibilityLabel="Go back" onPress={handleSafeBack} style={{ marginLeft: 15 }}>
                  <Ionicons name="chevron-back" size={24} color={colors.primary} />
                </TouchableOpacity>
              ),
            }}
          />
        </Stack.Protected>
      </Stack>
      <StatusBar style={isDark ? 'light' : 'dark'} />
    </>
  );
}

export default function RootLayout() {
  const [appReady, setAppReady] = useState(false);
  const [startupComplete, setStartupComplete] = useState(false);
  const finishStartup = useCallback(() => setStartupComplete(true), []);

  return (
    <ThemeProvider>
      <View style={{ flex: 1 }} onLayout={() => setAppReady(true)}>
        <RootLayoutNav />
        {!startupComplete && <StartupSplash ready={appReady} onFinish={finishStartup} />}
      </View>
    </ThemeProvider>
  );
}
