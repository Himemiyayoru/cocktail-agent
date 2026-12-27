import { useState, useRef, useEffect, useCallback, type ComponentRef } from 'react';
import { View, Text, TextInput, StyleSheet, TouchableOpacity, ScrollView, ActivityIndicator, KeyboardAvoidingView, Platform, Image as RNImage, Keyboard, Switch, Modal, Alert, Linking } from 'react-native';
import { useTheme } from '../../context/ThemeContext';
import { Ionicons, MaterialIcons } from '@expo/vector-icons';
import { useOnDeviceSpeech } from '../../lib/useOnDeviceSpeech';
import { appendDictation, chatPayload, needsSubscription } from '../../lib/bobChat';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { useFocusEffect, useRouter } from 'expo-router';
import { DrinkPhoto } from '../../components/DrinkPhoto';
import { useInventory } from '../../hooks/useInventory';
import { apiRequest } from '../../lib/api';
import { BobAccess, fetchBobPrice, BOB_PRIVACY_URL, BOB_TERMS_URL, clearStoredBobAccess, deleteAccount, purchaseBob, readStoredBobAccess, restoreBob } from '../../lib/subscription';

function BobDrinkThumbnail({ drinkName, size = 60, colors }: { drinkName: string, size?: number, colors: any }) {
  return (
    <View style={[styles.thumbnailContainer, { width: size, height: size, backgroundColor: colors.background, borderColor: colors.border }]}>
      <DrinkPhoto name={drinkName} style={{ width: '100%', height: '100%' }} iconColor={colors.subtext} iconSize={size * 0.5} />
    </View>
  );
}

interface Message {
  id: string;
  role: 'user' | 'bob';
  text: string;
  recipe_id?: number;
  recipe_name?: string;
  glass_type?: string;
}

export default function BobScreen() {
  const { colors, isDark } = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();

  const themePrimary = isDark ? colors.primary : '#111111';
  const themePrimaryText = isDark ? '#000000' : '#FFFFFF';

  const [inputText, setInputText] = useState('');
  const [messages, setMessages] = useState<Message[]>([{
    id: '0', role: 'bob', text: "I'm Bob. I've been mixing drinks here for 30 years. What's your poison today?"
  }]);

  const [loading, setLoading] = useState(false);
  const scrollViewRef = useRef<ComponentRef<typeof ScrollView>>(null);
  const inputRef = useRef<ComponentRef<typeof TextInput>>(null);
  const [inputMode, setInputMode] = useState<'text' | 'voice'>('text');

  const mounted = useRef(true);
  const chatRequest = useRef<AbortController | null>(null);
  const { inventory, loaded: inventoryLoaded, error: inventoryError } = useInventory();
  const [useCabinet, setUseCabinet] = useState(false);
  const [requestError, setRequestError] = useState<string | null>(null);
  const [failedRequest, setFailedRequest] = useState<{ text: string; inventory: string[]; useCabinet: boolean } | null>(null);
  const [access, setAccess] = useState<BobAccess | null>(null);
  const [accessReady, setAccessReady] = useState(false);
  const [paywallBusy, setPaywallBusy] = useState(false);
  const [paywallError, setPaywallError] = useState<string | null>(null);
  const [sheet, setSheet] = useState<'account' | 'plan' | 'consent' | 'delete' | null>(null);
  const [price, setPrice] = useState<string | null>(null);
  const [priceAttempt, setPriceAttempt] = useState(0);
  const consent = useRef<'text' | 'cabinet' | null>(null);
  const pendingRetry = useRef(false);
  const isLocked = needsSubscription(access);
  const { handlePressIn, handlePressOut, isRecording, isTranscribing, isMicBusy, micSessionBusy, cancelSpeech } =
    useOnDeviceSpeech({
      disabled: loading || !access || isLocked || !!sheet,
      onText: text => {
        setInputText(old => appendDictation(old, text));
        setInputMode('text');
        setRequestError(null);
        setFailedRequest(null);
      },
      onError: message => {
        setRequestError(message);
        if (message) {
          setFailedRequest(null);
          setInputMode('text');
        }
      },
    });
  const accessRef = useRef<BobAccess | null>(null);
  accessRef.current = access;

  const [refresh, setRefresh] = useState(0);
  useFocusEffect(useCallback(() => {
    let active = true;
    const previous = accessRef.current;
    const pendingChat = chatRequest.current;
    readStoredBobAccess(true).then((value) => {
      if (!active || pendingChat || chatRequest.current || previous !== accessRef.current) return;
      setAccess(value);
      setAccessReady(true);
    }).catch(() => {
      if (active) setAccessReady(true);
    });
    return () => { active = false; };
  }, [refresh]));

  useEffect(() => {
    if (sheet !== 'plan') return;
    let active = true;
    setPrice(null);
    setPaywallError(null);
    fetchBobPrice().then(result => {
      if (active) setPrice(result);
    }).catch(error => {
      if (active) setPaywallError(error instanceof Error ? error.message : 'Store prices are unavailable.');
    });
    return () => { active = false; };
  }, [sheet, priceAttempt]);

  const openSheet = (next: typeof sheet) => {
    if (paywallBusy) return;
    Keyboard.dismiss();
    cancelSpeech();
    setPaywallError(null);
    setPrice(null);
    setSheet(next);
  };

  const runAction = async (action: () => Promise<BobAccess | void>) => {
    if (paywallBusy) return;
    setPaywallBusy(true);
    setPaywallError(null);
    try {
      const updated = await action();
      if (!mounted.current) return;
      if (updated && updated.accessToken === accessRef.current?.accessToken) {
        setAccess(updated);
        setRequestError(null);
        setFailedRequest(null);
      }
      setSheet(null);
    } catch (error) {
      if (mounted.current) setPaywallError(error instanceof Error ? error.message : 'Please try again.');
    } finally {
      if (mounted.current) setPaywallBusy(false);
    }
  };
  const openLink = (url: string) => Linking.openURL(url).catch(() => {
    Alert.alert('Could not open the link', url);
  });

  async function loseAccess(error: unknown) {
    const status = (error as { status?: number }).status;
    if (status === 401) {
      await clearStoredBobAccess(accessRef.current?.accessToken);
      return true;
    }
    if (status !== 402) return false;
    setRequestError(error instanceof Error ? error.message : 'Your current allowance is used up.');
    setRefresh(old => old + 1);
    return true;
  }

  useEffect(() => {
    const hideSub = Keyboard.addListener('keyboardDidHide', () => {
      if (inputRef.current) inputRef.current.blur();
    });
    return () => hideSub.remove();
  }, []);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      chatRequest.current?.abort();
    };
  }, []);

  const sendMessage = async (retry = false) => {
    if (!accessRef.current || needsSubscription(accessRef.current)) return;
    if (chatRequest.current || micSessionBusy.current || isTranscribing || isRecording) return;
    const pending = retry && failedRequest ? failedRequest : { text: inputText.trim(), inventory: [...inventory], useCabinet };
    if (!pending.text || (pending.useCabinet && (!inventoryLoaded || inventoryError))) return;
    if (pending.text.length > 4000) {
      setRequestError('Please shorten your message to 4,000 characters.');
      return;
    }
    if (!consent.current || (pending.useCabinet && consent.current !== 'cabinet')) {
      pendingRetry.current = retry;
      openSheet('consent');
      return;
    }
    if (!retry) {
      setMessages(prev => [...prev, { id: `user-${Date.now()}`, role: 'user', text: pending.text }]);
      setInputText('');
    }
    const controller = new AbortController();
    chatRequest.current = controller;
    setLoading(true);
    setRequestError(null);
    setFailedRequest(null);
    try {
      const token = accessRef.current?.accessToken;
      if (!token) return;
      const json = await apiRequest<{ status: string; bob_says: string; recipe_id?: number; recipe_name?: string; glass_type?: string; free_chats_remaining?: number; subscribed?: boolean }>('/api/v2/chat_with_bob', {
        method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify(chatPayload(pending)),
        signal: controller.signal,
      }, 45000);
      if (typeof json.bob_says !== 'string') throw new Error('Bob could not reply. Please try again.');
      if (accessRef.current?.accessToken !== token) return;
      if (mounted.current && typeof json.free_chats_remaining === 'number') {
        setAccess((current) => current ? { ...current, freeChatsRemaining: json.free_chats_remaining ?? current.freeChatsRemaining, subscribed: Boolean(json.subscribed) } : current);
      }
      if (mounted.current && !controller.signal.aborted) setMessages(prev => [...prev, {
        id: `bob-${Date.now()}`, role: 'bob', text: json.bob_says,
        recipe_id: json.recipe_id, recipe_name: json.recipe_name, glass_type: json.glass_type,
      }]);
    } catch (error) {
      if (mounted.current && !(await loseAccess(error))) {
        setRequestError(controller.signal.aborted ? 'Request cancelled. Your message is available to retry.' : error instanceof Error ? error.message : 'Bob could not reply. Please try again.');
        setFailedRequest(pending);
      }
    } finally {
      chatRequest.current = null;
      if (mounted.current) {
        setLoading(false);
        if (controller.signal.aborted) setRefresh(old => old + 1);
      }
    }
  };

  const renderMessage = (msg: Message) => {
    const isUser = msg.role === 'user';
    return (
      <View key={msg.id} style={[styles.messageWrapper, isUser ? styles.messageWrapperUser : styles.messageWrapperBob]}>
        {!isUser && (
          <View style={styles.avatarContainer}>
            <RNImage source={require('../../../assets/images/bob.jpg')} style={[styles.realAvatar, { borderColor: themePrimary }]} />
          </View>
        )}
        <View style={{ flexShrink: 1 }}>
          <View style={[styles.messageBubble, { backgroundColor: isUser ? themePrimary : colors.card, borderColor: isUser ? themePrimary : colors.border }]}>
            <Text style={{ color: isUser ? themePrimaryText : colors.text, fontSize: 16, lineHeight: 22 }}>{msg.text}</Text>
          </View>

          {msg.recipe_id !== undefined && msg.recipe_name && (
            <TouchableOpacity
              style={[styles.recommendedCard, { backgroundColor: isDark ? 'rgba(255,255,255,0.05)' : 'rgba(0,0,0,0.02)', borderColor: colors.border }]}
              activeOpacity={0.7}
              onPress={() => router.push(`/recipe/${msg.recipe_id}`)}
            >
              <BobDrinkThumbnail drinkName={msg.recipe_name} size={50} colors={colors} />
              <View style={styles.recommendedTextContainer}>
                <Text style={[styles.recommendedTitle, { color: colors.text }]} numberOfLines={1}>{msg.recipe_name}</Text>
                <Text style={[styles.recommendedSubtitle, { color: themePrimary }]}>
                  {msg.glass_type?.toUpperCase()} • TAP TO VIEW RECIPE
                </Text>
              </View>
              <Ionicons name="chevron-forward" size={20} color={colors.subtext} />
            </TouchableOpacity>
          )}
        </View>
      </View>
    );
  };

  return (
    <KeyboardAvoidingView
      style={{ flex: 1, backgroundColor: colors.background }}
      behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      keyboardVerticalOffset={0}
    >
      <View style={[styles.container, { paddingTop: insets.top }]}>

        <View style={[styles.fixedHeader, { backgroundColor: colors.background, borderBottomColor: colors.border, paddingRight: 72 }]}>
          <View style={{ flex: 1 }}>
            <Text style={{ fontSize: 24, fontWeight: '900', color: colors.text, letterSpacing: 1 }}>ASK BOB</Text>
            <Text accessibilityLiveRegion="polite" style={{ fontSize: 13, color: colors.subtext }}>
              {!access ? 'Checking access' : access.subscribed ? 'Bob Monthly' : 'Free chats left · ' + access.freeChatsRemaining + ' of ' + access.freeChatsTotal}
            </Text>
          </View>
          <TouchableOpacity accessibilityRole="button" accessibilityLabel="Account and subscription"
            style={styles.accountButton} onPress={() => openSheet('account')}>
            <Ionicons name="person-circle-outline" color={colors.text} size={28} />
          </TouchableOpacity>
        </View>

        <Modal visible={sheet !== null} transparent animationType="fade" onRequestClose={() => openSheet(null)}>
          <View style={styles.overlay}>
            <View accessibilityViewIsModal style={[styles.panel, { backgroundColor: colors.card, borderColor: colors.border }]}>
              <ScrollView contentContainerStyle={styles.paywall} keyboardShouldPersistTaps="handled">
                <View style={styles.panelHeader}>
                  <Text accessibilityRole="header" style={{ flex: 1, color: colors.text, fontSize: 23, fontWeight: '900' }}>
                    {sheet === 'plan' ? 'Bob Monthly' : sheet === 'consent' ? 'Send to Bob?' : sheet === 'delete' ? 'Delete account?' : 'Your account'}
                  </Text>
                  <TouchableOpacity accessibilityRole="button" accessibilityLabel="Close" style={styles.accountButton} disabled={paywallBusy} onPress={() => openSheet(null)}>
                    <Ionicons name="close" size={24} color={colors.text} />
                  </TouchableOpacity>
                </View>
                {sheet === 'consent' && <>
                  <Text style={[styles.description, { color: colors.text }]}>
                    Bob sends your message to our server and Groq for an AI reply. With cabinet matching on, our server also uses your ingredient list to narrow the recipe choices. Audio stays on your device.
                  </Text>
                  <Text style={[styles.caption, { color: colors.subtext }]}>Allow this for this session? You can still browse recipes if you decline.</Text>
                  <TouchableOpacity accessibilityRole="button" style={[styles.paywallButton, { backgroundColor: themePrimary }]}
                    onPress={() => {
                      const retry = pendingRetry.current;
                      consent.current = (retry ? failedRequest?.useCabinet : useCabinet) ? 'cabinet' : 'text';
                      setSheet(null);
                      void sendMessage(retry);
                    }}>
                    <Text style={{ color: themePrimaryText, fontWeight: '800' }}>Allow and send</Text>
                  </TouchableOpacity>
                  <TouchableOpacity accessibilityRole="button" style={styles.linkButton} onPress={() => openSheet(null)}>
                    <Text style={{ color: colors.text, fontWeight: '600' }}>Keep editing</Text>
                  </TouchableOpacity>
                </>}
                {sheet === 'account' && <>
                  <Text style={[styles.description, { color: colors.text }]}>
                    {access?.subscribed ? 'Bob Monthly is active.' : access ? access.freeChatsRemaining + ' free chats remaining on this account.' : 'Connect to the internet to check your account.'}
                  </Text>
                  {!access?.subscribed && access &&
                    <TouchableOpacity accessibilityRole="button" style={[styles.paywallButton, { backgroundColor: themePrimary }]} onPress={() => openSheet('plan')}>
                      <Text style={{ color: themePrimaryText, fontWeight: '800' }}>View monthly plan</Text>
                    </TouchableOpacity>}
                  {access?.subscribed && Platform.OS !== 'web' &&
                    <TouchableOpacity accessibilityRole="link" style={styles.linkButton} onPress={() => openLink(Platform.OS === 'ios' ? 'https://apps.apple.com/account/subscriptions' : 'https://play.google.com/store/account/subscriptions?sku=bob_monthly&package=com.bob.specialblend')}>
                      <Text style={{ color: themePrimary, fontWeight: '700' }}>Manage subscription</Text>
                    </TouchableOpacity>}
                  <TouchableOpacity accessibilityRole="button" disabled={paywallBusy || loading} style={styles.linkButton}
                    onPress={() => runAction(() => clearStoredBobAccess(access?.accessToken))}>
                    <Text style={{ color: colors.text, fontWeight: '700' }}>Sign out</Text>
                  </TouchableOpacity>
                  <TouchableOpacity accessibilityRole="button" disabled={paywallBusy || loading || !access} style={styles.linkButton} onPress={() => openSheet('delete')}>
                    <Text style={{ color: isDark ? '#FF9898' : '#B72E34', fontWeight: '600' }}>Delete account</Text>
                  </TouchableOpacity>
                </>}
                {sheet === 'delete' && <>
                  <Text style={[styles.description,{color: colors.text}]}>Your sign-in and sessions will be removed permanently. Deletion does not reset your free chats or cancel a store subscription. Manage any recurring payments in your store account.</Text>
                  <TouchableOpacity accessibilityRole="button" style={[styles.paywallButton,{ backgroundColor:'#AB2027' }]} disabled={paywallBusy} onPress={() => runAction(deleteAccount)}>
                    <Text style={{ color: '#fff', fontWeight: '700' }}>Permanently delete account</Text>
                  </TouchableOpacity>
                  <TouchableOpacity accessibilityRole="button" disabled={paywallBusy} style={styles.linkButton} onPress={() => openSheet('account')}>
                    <Text style={{ color: colors.text, fontWeight: '700' }}>Cancel</Text>
                  </TouchableOpacity>
                </>}
                {sheet === 'plan' && <>
                  <Text style={[styles.description, { color: colors.text }]}>Get personalized cocktail recommendations from Bob. The recipe library, cabinet, recipe studio and saved drinks stay free.</Text>
                  <Text style={[styles.caption, { color: colors.subtext }]}>AI usage is limited each month and resets on renewal. Usage varies by message length. Your store renews this subscription monthly until you cancel in your store settings.</Text>
                  {price ? <TouchableOpacity accessibilityRole="button" disabled={paywallBusy} style={[styles.paywallButton, { backgroundColor: themePrimary }]} onPress={() => runAction(() => purchaseBob(price))}>
                    <Text style={{ color: themePrimaryText, fontSize: 16, fontWeight: '800' }}>Subscribe · {price} / month</Text>
                  </TouchableOpacity> : paywallError ?
                    <TouchableOpacity accessibilityRole="button" disabled={paywallBusy} style={styles.linkButton} onPress={() => setPriceAttempt(old => old + 1)}>
                      <Text style={{ color: themePrimary, fontWeight: '700' }}>Check availability again</Text>
                    </TouchableOpacity> : <ActivityIndicator color={themePrimary} />}
                </>}
                {(sheet === 'plan' || sheet === 'account') && !!access && Platform.OS !== 'web' &&
                  <TouchableOpacity accessibilityRole="button" style={styles.linkButton} disabled={paywallBusy || loading} onPress={() => runAction(restoreBob)}>
                    <Text style={{ color: colors.text, fontWeight: '700' }}>Restore subscription</Text>
                  </TouchableOpacity>}
                {paywallBusy && <ActivityIndicator color={themePrimary} />}
                {paywallError && <Text accessibilityRole="alert" style={[styles.caption, { color: colors.text }]}>{paywallError}</Text>}
                <View style={[styles.links, { borderTopColor: colors.border }]}>
                  <TouchableOpacity accessibilityRole="link" style={styles.linkButton} onPress={() => openLink(BOB_PRIVACY_URL)}>
                    <Text style={{ color: colors.subtext }}>Privacy policy</Text>
                  </TouchableOpacity>
                  <TouchableOpacity accessibilityRole="link" style={styles.linkButton} onPress={() => openLink(BOB_TERMS_URL)}>
                    <Text style={{ color: colors.subtext }}>Terms of use</Text>
                  </TouchableOpacity>
                </View>
              </ScrollView>
            </View>
          </View>
        </Modal>
        {!accessReady ? <ActivityIndicator style={{ marginTop: 40 }} color={themePrimary} /> : !access ?
          <View style={{ padding: 24, gap: 16 }}>
            <Text style={[styles.description, { color: colors.text }]}>Connect to check your Bob access. Your saved recipes are still available.</Text>
            <TouchableOpacity accessibilityRole="button" style={[styles.paywallButton, {backgroundColor: themePrimary}]}
              onPress={() => { setAccessReady(false); setRefresh(n => n + 1); }}>
              <Text style={{color: themePrimaryText, fontWeight:'700'}}>Reconnect</Text>
            </TouchableOpacity>
          </View> : <>
        <View style={[styles.cabinetRow, { borderBottomColor: colors.border }]}>
          <View style={{ flex: 1 }}>
            <Text style={{ color: colors.text, fontWeight: '600' }}>Use only my cabinet</Text>
            <Text style={{ color: colors.subtext, fontSize: 12 }}>{useCabinet ? `${inventory.length} ingredients · only complete recipes` : 'Explore the full recipe catalog'}</Text>
          </View>
          <Switch accessibilityLabel="Use only my cabinet" value={useCabinet} onValueChange={setUseCabinet} disabled={loading || isLocked || !inventoryLoaded} />
        </View>
        {useCabinet && inventoryError && <Text accessibilityRole="alert" style={{ color: colors.text, padding: 16 }}>Your cabinet could not be saved or loaded. Open My Cabinet to retry.</Text>}

        <ScrollView
          ref={scrollViewRef}
          contentContainerStyle={styles.chatContainer}
          onContentSizeChange={() => scrollViewRef.current?.scrollToEnd({ animated: true })}
          keyboardShouldPersistTaps="handled"
        >
          {messages.map(renderMessage)}
          {loading && (
            <View style={styles.loadingContainer}>
              <ActivityIndicator size="small" color={themePrimary} />
              <Text style={[styles.loadingText, { color: colors.subtext }]}>Bob is mixing...</Text>
              <TouchableOpacity accessibilityRole="button" onPress={() => chatRequest.current?.abort()} style={{ padding: 12 }}><Text style={{ color: colors.text }}>Cancel</Text></TouchableOpacity>
            </View>
          )}
        </ScrollView>

        {requestError && <View accessibilityRole="alert" style={[styles.errorRow, { backgroundColor: colors.card, borderColor: colors.border }]}>
          <Text style={{ color: colors.text, flex: 1 }}>{requestError}</Text>
          {failedRequest && <TouchableOpacity accessibilityRole="button" disabled={loading} onPress={() => sendMessage(true)} style={{ padding: 12 }}><Text style={{ color: themePrimary, fontWeight: '700' }}>Retry</Text></TouchableOpacity>}
        </View>}
        {isLocked ? (
          <View style={[styles.lockedRow, {backgroundColor: colors.card, borderTopColor: colors.border}]}>
            <Text style={[styles.caption, {color: colors.subtext, flex: 1}]}>Free chats used up. Subscribe to keep chatting.</Text>
            <TouchableOpacity accessibilityRole="button" disabled={loading} style={[styles.paywallButton, { backgroundColor: themePrimary }]} onPress={() => openSheet('plan')}>
              <Text style={{color: themePrimaryText, fontWeight: '800'}}>View plan</Text>
            </TouchableOpacity>
          </View>
        ) : <>
        {isTranscribing && <Text accessibilityLiveRegion="polite" style={{ color: colors.subtext, paddingHorizontal: 20 }}>Finishing on device. Review your text before sending.</Text>}
        <View style={[styles.inputContainer, { backgroundColor: colors.card, borderTopColor: colors.border, paddingBottom: 12 }]}>
          {Platform.OS !== 'web' && <TouchableOpacity accessibilityRole="button" accessibilityLabel={inputMode === 'text' ? 'Use on-device dictation' : 'Use keyboard'} style={styles.modeButton} onPress={() => setInputMode(prev => prev === 'text' ? 'voice' : 'text')} disabled={isMicBusy || isTranscribing || loading}>
            {inputMode === 'text' ? <Ionicons name="mic-outline" size={26} color={colors.text} /> : <MaterialIcons name="keyboard" size={26} color={colors.text} />}
          </TouchableOpacity>}

          {inputMode === 'text' ? (
            <TextInput
              ref={inputRef}
              style={[styles.input, { color: colors.text, backgroundColor: colors.background, borderColor: colors.border }]}
              value={inputText}
              onChangeText={text => { setInputText(text); setRequestError(null); setFailedRequest(null); }}
              maxLength={4000}
              returnKeyType="send"
              accessibilityLabel="Message for Bob"
              onSubmitEditing={() => sendMessage()}
              editable={!isTranscribing}
              placeholder="Tell Bob what you want..."
              placeholderTextColor={colors.subtext}
            />
          ) : (
            <TouchableOpacity
              style={[styles.holdToTalkButton, { backgroundColor: isRecording ? themePrimary : colors.background, borderColor: colors.border }]}
              accessibilityRole="button" accessibilityLabel="Hold to dictate on device"
              onPressIn={handlePressIn} onPressOut={handlePressOut} activeOpacity={0.7}
            >
              <Text style={[styles.holdToTalkText, { color: isRecording ? themePrimaryText : colors.text }]}>
                {isRecording ? "Release to finish" : isTranscribing ? "Transcribing…" : isMicBusy ? "Preparing microphone…" : "Hold to dictate on device"}
              </Text>
            </TouchableOpacity>
          )}

          <TouchableOpacity
            style={[styles.sendButton, { backgroundColor: inputText.trim() && inputMode === 'text' ? themePrimary : colors.border, opacity: inputMode === 'text' ? 1 : 0 }]}
            accessibilityLabel="Send message" onPress={() => sendMessage()} disabled={!inputText.trim() || loading || isTranscribing || inputMode === 'voice' || (useCabinet && (!inventoryLoaded || !!inventoryError))}
          >
            <Ionicons name="send" size={18} color={inputText.trim() ? themePrimaryText : colors.subtext} />
          </TouchableOpacity>
        </View>
        </>}
        </>}
      </View>
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  cabinetRow: { flexDirection: 'row', alignItems: 'center', paddingHorizontal: 20, paddingVertical: 12, borderBottomWidth: 1, gap: 12 },
  errorRow: { flexDirection: 'row', alignItems: 'center', marginHorizontal: 16, marginBottom: 8, padding: 12, borderRadius: 10, borderWidth: 1 },
  fixedHeader: {
    flexDirection: 'row',
    justifyContent: 'flex-start',
    alignItems: 'center',
    paddingHorizontal: 20,
    paddingVertical: 15,
    borderBottomWidth: 1,
    zIndex: 10,
  },
  chatContainer: { padding: 16, paddingBottom: 20 },
  messageWrapper: { flexDirection: 'row', marginBottom: 20, maxWidth: '85%' },
  messageWrapperUser: { alignSelf: 'flex-end', justifyContent: 'flex-end' },
  messageWrapperBob: { alignSelf: 'flex-start' },
  avatarContainer: { marginRight: 10, marginTop: 2, justifyContent: 'flex-start' },
  realAvatar: { width: 38, height: 38, borderRadius: 19, borderWidth: 1.5 },
  messageBubble: { padding: 14, borderRadius: 16, borderWidth: 1 },
  recommendedCard: { marginTop: 10, padding: 10, borderRadius: 16, borderWidth: 1, flexDirection: 'row', alignItems: 'center' },
  thumbnailContainer: { borderRadius: 12, borderWidth: 1, justifyContent: 'center', alignItems: 'center', overflow: 'hidden' },
  recommendedTextContainer: { flex: 1, marginLeft: 12 },
  recommendedTitle: { fontSize: 16, fontWeight: 'bold', marginBottom: 4 },
  recommendedSubtitle: { fontSize: 10, fontWeight: '800', letterSpacing: 0.5 },
  loadingContainer: { flexDirection: 'row', alignItems: 'center', marginVertical: 10, alignSelf: 'flex-start', marginLeft: 44 },
  loadingText: { marginLeft: 8, fontSize: 12, fontStyle: 'italic' },
  inputContainer: { flexDirection: 'row', padding: 12, borderTopWidth: 1, alignItems: 'center', minHeight: 70 },
  modeButton: { width: 40, height: 40, justifyContent: 'center', alignItems: 'center', marginRight: 8 },
  input: { flex: 1, borderWidth: 1, borderRadius: 20, paddingHorizontal: 16, paddingVertical: 10, fontSize: 16, marginRight: 8, minHeight: 44 },
  holdToTalkButton: { flex: 1, borderWidth: 1, borderRadius: 20, justifyContent: 'center', alignItems: 'center', marginRight: 8, minHeight: 44 },
  holdToTalkText: { fontSize: 16, fontWeight: '600' },
  sendButton: { width: 44, height: 44, borderRadius: 22, justifyContent: 'center', alignItems: 'center' },
  overlay: { flex: 1, backgroundColor: 'rgba(0,0,0,0.64)', justifyContent: 'center', padding: 18 },
  panel: { alignSelf: 'center', width: '100%', maxWidth: 440, maxHeight: '88%', borderWidth: 1, borderRadius: 24, overflow: 'hidden' },
  panelHeader: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  accountButton: { width: 44, height: 44, alignItems: 'center', justifyContent: 'center' },
  linkButton: { minHeight: 44, alignItems: 'center', justifyContent: 'center', paddingHorizontal: 4 },
  links: { borderTopWidth: 1, flexDirection: 'row', justifyContent: 'space-between', flexWrap: 'wrap', paddingTop: 8 },
  description: { fontSize: 16, lineHeight: 23 },
  caption: { fontSize: 14, lineHeight: 20 },
  paywall: { padding: 22, gap: 12 },
  lockedRow: { flexDirection: 'row', padding: 16, borderTopWidth: 1, gap: 14, alignItems: 'center' },
  paywallButton: { minHeight: 48, borderRadius: 14, alignItems: 'center', justifyContent: 'center', paddingHorizontal: 16 },
});
