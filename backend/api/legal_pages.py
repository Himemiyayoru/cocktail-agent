"""Public, no-login pages linked by the app and store listings."""
from fastapi.responses import HTMLResponse


def _page(title, body):
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — Bob's Special Blend</title>
<style>
:root {{ color-scheme:light dark }}
body {{ font: 1rem/1.65 system-ui,sans-serif; max-width:42rem; margin:auto; padding:2.5rem 1.25rem }}
header,footer {{ font-size:.93rem }}
header {{ border-bottom:1px solid #8888; padding-bottom:1rem; font-weight:650 }}
footer {{ border-top:1px solid #8888; padding-top:1rem; margin-top:2rem }}
h1,h2 {{ line-height:1.2 }}
h1 {{ font: bold 2.1rem Georgia,serif }}
h2 {{ margin:1.75rem 0 .5rem; font-size:1.22rem }}
p {{ margin:.55rem 0 }}
a {{ color:inherit; text-underline-offset:.18em; overflow-wrap:anywhere }}
</style>
</head>
<body>
<header>Bob’s Special Blend</header>
<main><h1>{title}</h1><p>Updated December 25, 2026</p>{body}</main>
<footer><a href="/privacy">Privacy policy</a> · <a href="/terms">Terms of use</a> ·
<a href="mailto:himemiyayoru@hotmail.com">Contact support</a></footer>
</body>
</html>"""


_PRIVACY = _page("Privacy policy", """
<p>Bob’s Special Blend is a cocktail recipe app for adults of legal drinking age. It is not directed at children. We use your information to run the app, protect accounts and manage access. We do not sell your personal information or use it for advertising.</p>
<h2>Account and local data</h2>
<p>When you sign up, our server stores an account ID, your email, a salted password hash, session records and how many free messages you have used. If phone sign-in is enabled and you choose it, we use your phone number to identify you and Twilio to deliver a verification code.</p>
<p>The app stores a sign-in token on your device. Your cabinet and saved recipes stay on that device. Signing out does not remove them, so another person using this installation could see them. Remove them in the app or clear the app’s local data to erase them.</p>
<h2>Messages, recommendations and dictation</h2>
<p>The app sends requests to our server hosted on Render. Matching recipes or finding substitutions may send ingredient names. When you send a message to Ask Bob, our server sends the text and a list of candidate cocktails to Groq to generate a reply. That list may reflect your cabinet. Avoid including private information in your message.</p>
<p>The new dictation feature uses the device’s own offline speech recognition when available. The app does not upload audio from that feature. You can review the text before sending it. Earlier versions could send audio to our server for transcription by OpenAI. This cloud feature is disabled by default.</p>
<p>Our app server does not save a conversation history or keep audio recordings. Hosting and service providers may process request and diagnostic data under their own policies. Network addresses can be used for rate limits and may appear in operational logs.</p>
<h2>Purchases</h2>
<p>Apple or Google handles payment. We receive purchase proof to verify the subscription and record the store transaction identifier, subscription expiry and usage amounts. We do not receive your card number. We use these records to restore purchases, apply usage limits and prevent duplicate use.</p>
<h2 id="deletion">Delete your account and data</h2>
<p>In Bob’s Special Blend, open Ask Bob, tap the account icon and choose Delete account. If you cannot use the app, <a href="mailto:himemiyayoru@hotmail.com?subject=Delete%20my%20Bob%20data">email himemiyayoru@hotmail.com</a> with the subject “Delete my Bob data”. Identify the account you used so we can verify ownership. Never send passwords or verification codes.</p>
<p>Account deletion removes sign-in information and sessions and disconnects the account from purchases. We keep a hashed sign-in identifier and free-message count to prevent repeated trials. Separate transaction and usage records remain for subscription verification and usage control. To request removal of these records, use the email address above. Store purchase history is managed separately by Apple or Google.</p>
<p>Deleting the account does not cancel a store subscription. See <a href="/terms#subscriptions">subscription management</a>. Contact <a href="mailto:himemiyayoru@hotmail.com">himemiyayoru@hotmail.com</a> with privacy questions.</p>
""")

_TERMS = _page("Terms of use", """
<p>Bob’s Special Blend is intended for people of legal drinking age. Recipe values are estimates. Check ingredient names and quantities yourself, especially when using AI suggestions or dictated text.</p>
<h2>Free features and Ask Bob</h2>
<p>Sign in to browse the recipe library, search, manage your cabinet and save recipe variations for free. New accounts receive three free Ask Bob messages in total. Completing the trial does not trigger a charge. To continue chatting after the trial, subscribe through the app.</p>
<h2 id="subscriptions">Monthly subscription</h2>
<p>Ask Bob unlocks additional AI messages for one month at the price shown by your store before purchase. Payment goes through your Apple or Google account. The subscription renews automatically each month until you cancel. To avoid a renewal, cancel before the next billing date using your store’s settings.</p>
<p>AI messages require internet access. Each account has usage limits for both the paid subscription period and the calendar month (UTC). These limits apply across devices and stores. Message length and the size of the recipe list affect usage. Chat pauses when a limit is reached and resumes when both allowances are available. The other recipe tools remain available. You won’t be charged for extra messages.</p>
<p>Use Restore purchases with your original Bob and store accounts to recover access. Deleting the app or Bob account does not cancel your subscription.</p>
<p>Manage subscriptions on <a href="https://apps.apple.com/account/subscriptions">Apple</a> or <a href="https://play.google.com/store/account/subscriptions">Google Play</a>. See the <a href="https://www.apple.com/legal/internet-services/itunes/dev/stdeula/">Apple standard license agreement</a> for iOS and <a href="https://play.google.com/about/play-terms/">Google Play terms</a> for Android.</p>
<h2>Questions</h2>
<p>For help with subscription access or account issues, email <a href="mailto:himemiyayoru@hotmail.com">himemiyayoru@hotmail.com</a>.</p>
""")


def register(app):
    @app.get("/privacy", response_class=HTMLResponse)
    def privacy_policy():
        return _PRIVACY

    @app.get("/terms", response_class=HTMLResponse)
    def terms_of_use():
        return _TERMS
