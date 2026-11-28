"""Privacy Policy and Terms of Service pages (/privacy and /terms).

The text describes what this codebase actually does with data. If you change what is collected, stored, sent
to third parties or kept, update the matching section here.

Operator details come from settings (LEGAL_ENTITY, LEGAL_CONTACT_EMAIL, LEGAL_ADDRESS, LEGAL_JURISDICTION).
Until they are filled in, the pages show clearly marked placeholders. The text is not legal advice: have it
reviewed for your jurisdiction before launch.
"""

from __future__ import annotations

from html import escape

from app.settings import Settings

PROVIDER_LINKS = {
    "gemini": ("Google Gemini API", "https://ai.google.dev/gemini-api/terms"),
    "openai": ("OpenAI API", "https://openai.com/policies/business-terms/"),
}


def _value(text: str, placeholder: str) -> str:
    text = text.strip()
    return escape(text) if text else f'<mark class="todo">[{escape(placeholder)}]</mark>'


def _facts(settings: Settings) -> dict:
    name, link = PROVIDER_LINKS.get(settings.provider_name, ("the configured AI provider", ""))
    contact = settings.legal_contact_email.strip()
    return {
        "entity": _value(settings.legal_entity, "Operator name, set LEGAL_ENTITY"),
        "contact": (f'<a href="mailto:{escape(contact, quote=True)}">{escape(contact)}</a>' if contact
                    else _value("", "Contact email, set LEGAL_CONTACT_EMAIL")),
        "address": _value(settings.legal_address, "Postal address, set LEGAL_ADDRESS"),
        "jurisdiction": _value(settings.legal_jurisdiction, "Governing law, set LEGAL_JURISDICTION"),
        "date": escape(settings.legal_effective_date),
        "ai": escape(name),
        "ai_terms": (f'<a href="{link}" target="_blank" rel="noopener">{escape(name)} terms</a>' if link
                     else "the provider's terms"),
        "gemini": settings.provider_name == "gemini",
        "email": settings.email_backend is not None,
        "google": settings.google_enabled,
        "keep": settings.public_max_repositories,
        "reset_minutes": settings.password_reset_minutes,
        "placeholders": not (settings.legal_entity.strip() and contact and settings.legal_jurisdiction.strip()),
    }


def privacy_html(settings: Settings) -> str:
    f = _facts(settings)
    google_signin = (
        "<li><strong>Google sign-in.</strong> If you choose “Continue with Google”, Google tells us your Google "
        "account ID, email address, whether Google has verified it, and your name. We do not receive your Google "
        "password or access to anything else in your Google account.</li>" if f["google"] else
        "<li><strong>Google sign-in</strong> (when offered). Google would tell us your Google account ID, email "
        "address, whether it is verified, and your name, nothing else.</li>")
    mail = ("an email service we use to send password-reset links (it receives your email address and the "
            "message)" if f["email"] else
            "an email service, once enabled, to send password-reset links (it receives your email address and "
            "the message)")
    training = (
        "<p class=\"callout\"><strong>Important:</strong> this site may use Google's <em>free</em> Gemini API tier. "
        "On that tier Google may use submitted content, including code you import, to improve its products, and "
        "people at Google may review it. <strong>Do not import confidential or proprietary code</strong> unless "
        "the operator has told you the site uses a paid tier.</p>" if f["gemini"] else "")
    return _page("Privacy Policy", f, f"""
<p class="lede">This policy explains what CodePrism collects when you use this site, why, who else sees it,
how long it is kept and the choices you have. CodePrism is operated by {f["entity"]} (“we”, “us”).</p>

<h2>1. What we collect</h2>
<ul>
  <li><strong>Account details.</strong> Your name and email address. If you create a password we store only a
  salted scrypt hash of it, never the password itself.</li>
  {google_signin}
  <li><strong>Code and files you add.</strong> Source code, documentation and configuration files you upload or
  import from a public GitHub repository, and the GitHub address and commit you imported. Files whose names
  look like secrets (for example <code>.env</code>, <code>*secret*</code>, <code>*password*</code>,
  <code>id_rsa</code>) are skipped automatically, but you are responsible for not adding sensitive data.</li>
  <li><strong>What we generate from your code.</strong> Plain-English summaries (“what it does”, “what can go
  wrong”, “what it connects to”), the numerical embeddings (vectors) of those summaries, a dependency map,
  playbooks and analysis results.</li>
  <li><strong>Questions you ask.</strong> Your question and the relevant code are sent to the AI provider to write
  an answer. We do not keep a server-side history of your questions; your browser keeps your last 25 on your
  device (see section 6).</li>
  <li><strong>Security and usage data.</strong> Sign-in sessions (stored only as a SHA-256 hash of a random
  token), the time you last signed in, and per-hour request counters used for rate limiting, which are keyed to
  a one-way hash of your IP address and deleted after about two hours. Our hosting provider may keep standard
  web-server logs (IP address, time, page requested).</li>
  <li><strong>Optional API key.</strong> If you paste your own Gemini API key, it stays in your browser tab
  (sessionStorage, cleared when the tab closes). It is sent with your requests and used only for them; we never
  store or log it.</li>
</ul>

<h2>2. Why we use it</h2>
<ul>
  <li>To create and secure your account and keep you signed in (performance of our agreement with you).</li>
  <li>To analyse the code you add and answer your questions about it: that is the service.</li>
  <li>To keep the site safe and available: rate limits, abuse prevention and debugging (our legitimate
  interests).</li>
  <li>To send account emails you ask for, such as password-reset links. We do not send marketing email and we
  do not sell or rent your data.</li>
</ul>

<h2>3. Who else receives it</h2>
<p>We share data only with the service providers needed to run CodePrism:</p>
<ul>
  <li><strong>{f["ai"]}</strong>: function source code, surrounding context and your questions, to produce
  summaries, embeddings and answers. Their use is governed by {f["ai_terms"]}.</li>
  <li><strong>Our hosting and database providers</strong>, which store the data listed above on our behalf.</li>
  <li><strong>GitHub</strong>, when you import a repository: we download the public archive you ask for.</li>
  <li><strong>Google</strong>, if you use Google sign-in.</li>
  <li>{mail}.</li>
</ul>
{training}
<p>We may also disclose data if the law requires it, or to protect the rights, safety or property of our users
or others. These providers may process data outside your country; where required we rely on appropriate
safeguards such as standard contractual clauses.</p>

<h2>4. Who can see your projects</h2>
<p>Projects you upload or import are <strong>private to your account</strong>: other users cannot list, open,
search or ask questions about them. Shared demo projects are visible to everyone. The two <strong>demo
accounts</strong> are shared by everyone who uses them, so anything imported while signed in to a demo account
is visible to other demo users.</p>

<h2>5. How long we keep it</h2>
<ul>
  <li>Your account and projects: until you delete them. Each account keeps up to {f["keep"]} projects; adding
  more removes the oldest.</li>
  <li>Password-reset links: until used or {f["reset_minutes"]} minutes, whichever is sooner.</li>
  <li>Sign-in sessions: 30 days, or until you sign out.</li>
  <li>Rate-limit counters: about two hours.</li>
  <li>When you delete your account, your account record, sessions, reset links and private projects (including
  stored code, summaries and vectors) are deleted straight away. Backups held by our database provider are
  overwritten on their normal schedule.</li>
</ul>

<h2>6. Cookies and browser storage</h2>
<p>We use one strictly necessary cookie, <code>cp_session</code>, to keep you signed in (HttpOnly, SameSite=Lax,
Secure over HTTPS, 30 days). We do not use advertising or analytics cookies or third-party trackers, and the
site loads no third-party scripts or fonts. Your browser also stores, on your device only: display preferences
and your last 25 questions (<code>localStorage</code>; clear them from the question history menu or your
browser settings), and your optional API key (<code>sessionStorage</code>, cleared when the tab closes).</p>

<h2>7. Your choices and rights</h2>
<ul>
  <li><strong>Delete</strong> any of your projects, or your whole account and everything in it, at any time from
  the account menu.</li>
  <li><strong>Access, correct or export</strong> your data, or object to or restrict how we use it: email
  {f["contact"]}. We will answer within 30 days.</li>
  <li>Depending on where you live (for example the EU/UK GDPR, India's Digital Personal Data Protection Act
  2023, or California's CCPA), you may also have the right to complain to your data-protection authority.</li>
</ul>

<h2>8. Security</h2>
<p>Passwords are hashed with scrypt, sessions and reset links are stored only as hashes, connections use HTTPS,
sign-in attempts are rate-limited, and requests from other websites are refused. No system is perfectly secure;
if we learn of a breach affecting your data we will tell you as the law requires.</p>

<h2>9. Children</h2>
<p>CodePrism is not intended for anyone under 16 (or the minimum age in your country), and we do not knowingly
collect their data. If you think a child has given us data, contact us and we will delete it.</p>

<h2>10. Changes</h2>
<p>We will post any changes here and update the date below. If a change is significant we will tell signed-in
users before it takes effect.</p>

<h2>11. Contact</h2>
<p>{f["entity"]}<br>{f["address"]}<br>{f["contact"]}</p>
""")


def terms_html(settings: Settings) -> str:
    f = _facts(settings)
    return _page("Terms of Service", f, f"""
<p class="lede">These terms are an agreement between you and {f["entity"]} (“we”, “us”) for your use of
CodePrism. By creating an account or using the site you accept them and our <a href="/privacy">Privacy
Policy</a>. If you use CodePrism for an organisation, you confirm you may accept these terms for it.</p>

<h2>1. The service</h2>
<p>CodePrism reads code you provide, writes AI summaries of each function, stores them as searchable vectors and
runs static analysis: answers to questions, a dependency map, impact analysis and incident playbooks. Code is
parsed, never executed. Features, limits (such as functions per import and requests per hour) and availability
may change.</p>

<h2>2. Your account</h2>
<ul>
  <li>Give accurate details and keep your password safe. You are responsible for activity on your account.</li>
  <li>You must be at least 16, or the minimum age to use online services in your country.</li>
  <li>Demo accounts are shared with everyone: anything you add while using one is visible to other demo users.</li>
  <li>You can delete your account at any time from the account menu.</li>
</ul>

<h2>3. Your code and content</h2>
<ul>
  <li><strong>You keep all rights</strong> to the code and files you add. You give us a limited licence to store,
  copy, process and send them to our service providers (including {f["ai"]}) only to provide CodePrism to you.
  This licence ends when you delete the content, except for copies in routine backups until they expire.</li>
  <li>Only add code you have the right to share with us and with those providers. Do not add personal data,
  credentials, secrets or anything you are not allowed to disclose.</li>
  <li>{"<strong>Do not add confidential or proprietary code</strong> while the site uses Google's free Gemini tier: Google may use submitted content to improve its products." if f["gemini"] else "Review your AI provider's data terms before adding confidential code."}</li>
</ul>

<h2>4. Acceptable use</h2>
<p>You agree not to:</p>
<ul>
  <li>break the law, or infringe anyone's intellectual property or privacy;</li>
  <li>upload malware, or code or data you have no right to share;</li>
  <li>try to access other users' projects or accounts, or test or bypass our security, rate limits or quotas;</li>
  <li>overload, scrape or disrupt the service, or use automated means beyond normal use of the API;</li>
  <li>use CodePrism to build a competing service from its outputs, or resell access without our permission.</li>
</ul>
<p>We may suspend or close accounts that break these rules, and remove the content involved.</p>

<h2>5. AI output</h2>
<p>Summaries, answers, maps, impact analyses and playbooks are generated automatically and <strong>can be wrong
or incomplete</strong>. They are a starting point for your own review, not a guarantee about how your software
behaves. Check them against the code (CodePrism links every claim to its source) before relying on them,
especially for security, production or financial decisions. You are responsible for decisions you make using
them.</p>

<h2>6. Third-party services</h2>
<p>CodePrism relies on third parties such as {f["ai"]}, GitHub, Google sign-in and our hosting and email
providers. Their own terms apply to their services, and we are not responsible for them.</p>

<h2>7. Our property</h2>
<p>The CodePrism software, name, logo and site design belong to us or our licensors. These terms do not give you
any rights in them other than to use the service.</p>

<h2>8. Fees</h2>
<p>CodePrism is currently free. If we introduce paid plans we will tell you beforehand; you will not be charged
without agreeing to it.</p>

<h2>9. Disclaimers</h2>
<p>CodePrism is provided <strong>“as is” and “as available”</strong>, without warranties of any kind, express or
implied, including fitness for a particular purpose, accuracy and non-infringement, to the fullest extent the
law allows. We do not promise the service will be uninterrupted, error-free or that stored data will never be
lost. Keep your own copies of your code.</p>

<h2>10. Limitation of liability</h2>
<p>To the fullest extent the law allows, we are not liable for indirect, incidental, special or consequential
damages, or for lost profits, revenue, data or goodwill. Our total liability for any claim relating to the
service is limited to the greater of the amount you paid us in the 12 months before the claim, or USD 100.
Nothing in these terms limits liability that cannot be limited by law.</p>

<h2>11. Indemnity</h2>
<p>You agree to compensate us for claims and costs arising from content you add or your breach of these terms,
to the extent the law allows.</p>

<h2>12. Ending use</h2>
<p>You can stop using CodePrism and delete your account at any time. We may suspend or end the service, or your
access, with notice where reasonable, or immediately for serious breaches. Sections 3 (licence end), 5, 9, 10, 11
and 13 survive.</p>

<h2>13. Governing law</h2>
<p>These terms are governed by the laws of {f["jurisdiction"]}, and its courts have jurisdiction, except where
the law of your country of residence gives you protections that cannot be waived.</p>

<h2>14. Changes</h2>
<p>We may update these terms. We will post changes here, update the date below and, for significant changes,
tell signed-in users before they take effect. Continuing to use CodePrism after that means you accept them.</p>

<h2>15. Contact</h2>
<p>{f["entity"]}<br>{f["address"]}<br>{f["contact"]}</p>
""")


LOGO = ('<svg class="prism-logo" viewBox="0 0 32 32" fill="none" aria-hidden="true"><defs>'
        '<linearGradient id="lg-f" x1="16" y1="4" x2="16" y2="27" gradientUnits="userSpaceOnUse">'
        '<stop class="pl-top"/><stop class="pl-bot" offset="1"/></linearGradient>'
        '<linearGradient id="lg-s" x1="8" y1="6" x2="24" y2="26" gradientUnits="userSpaceOnUse">'
        '<stop stop-color="#fff" stop-opacity=".55"/><stop offset="1" stop-color="#fff" stop-opacity="0"/>'
        '</linearGradient></defs><path class="beam" d="M.75 19.6 9.1 17.35"/>'
        '<path class="tri" d="M16 4.25 27.4 25.75H4.6Z" fill="url(#lg-f)" stroke="url(#lg-f)"/>'
        '<path class="facet" d="M16 4.25 27.4 25.75H4.6Z" stroke="url(#lg-s)"/>'
        '<path class="inner" d="M9.1 17.35 22.15 15.1"/><path class="ray r1" d="M21.55 14 31.25 9.6"/>'
        '<path class="ray r2" d="M22.75 16.25 31.25 15.7"/><path class="ray r3" d="M23.95 18.5 31.25 21.8"/></svg>')


def _page(title: str, f: dict, body: str) -> str:
    other = ("Terms of Service", "/terms") if title == "Privacy Policy" else ("Privacy Policy", "/privacy")
    draft = ('<div class="legal-draft" role="note"><strong>Draft.</strong> Highlighted items are placeholders: the '
             'operator must fill in LEGAL_ENTITY, LEGAL_CONTACT_EMAIL, LEGAL_ADDRESS and LEGAL_JURISDICTION '
             'before launch, and have this text reviewed by a lawyer.</div>' if f["placeholders"] else "")
    return f"""<!doctype html>
<html lang="en" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <meta name="robots" content="noindex">
  <title>{title} · CodePrism</title>
  <link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
  <link rel="stylesheet" href="/static/app.css">
  <script src="/static/prefs.js"></script>
</head>
<body class="legal-body">
  <header class="legal-top">
    <a class="brand" href="/" aria-label="CodePrism home">{LOGO}<span class="brand-name">Code<b>Prism</b></span></a>
    <nav class="legal-nav" aria-label="Legal"><a href="/privacy"{' aria-current="page"' if title == "Privacy Policy" else ''}>Privacy</a><a href="/terms"{' aria-current="page"' if title == "Terms of Service" else ''}>Terms</a><a class="btn btn-sm" href="/">Back to CodePrism</a></nav>
  </header>
  <main class="legal-doc">
    <p class="eyebrow">Legal</p>
    <h1>{title}</h1>
    <p class="legal-meta">Effective {f["date"]} · Last updated {f["date"]}</p>
    {draft}
    {body}
    <p class="legal-meta legal-foot">See also our <a href="{other[1]}">{other[0]}</a>.</p>
  </main>
</body>
</html>
"""
