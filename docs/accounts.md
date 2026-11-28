# Accounts, password reset and Google sign-in

Sign-in is on whenever `REQUIRE_LOGIN=true` (or `auto` with `DEPLOY_MODE=public`). Email and password sign-up
and the two demo accounts always work. Two more features are **optional and off until configured**: each one
turns on when its settings are in `.env` and the server is restarted.

| Feature | Switches on when | Until then |
| --- | --- | --- |
| Forgot password | `EMAIL_FROM` plus `SMTP_HOST` (or `RESEND_API_KEY`) are set | The "Forgot password?" link is hidden; the API answers 404 |
| Google sign-in | `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set | The "Continue with Google" button is hidden |

`GET /api/auth/session` reports both as `"password_reset"` and `"google"`; the sign-in page reads them.

## Forgot password

1. Pick any email service that offers **SMTP** (Amazon SES, SendGrid, Mailgun, Postmark, Brevo, Zoho,
   Google Workspace or Gmail with an app password, Microsoft 365) or use **Resend**'s API.
2. Verify your sending domain with that service (SPF/DKIM), so messages are not marked as spam.
3. Add to `.env`:

   ```dotenv
   EMAIL_FROM=CodePrism <no-reply@yourdomain.com>
   SMTP_HOST=smtp.sendgrid.net
   SMTP_PORT=587
   SMTP_USERNAME=apikey
   SMTP_PASSWORD=<your SMTP password or API key>
   PUBLIC_BASE_URL=https://your-site.example     # so links in emails point at the right address
   ```

   or, for Resend: `EMAIL_FROM=...` and `RESEND_API_KEY=re_...`.
4. Restart, then send yourself a test: `.venv/bin/python -m app.mailer you@example.com`.

To try the whole flow without a provider, set `EMAIL_PROVIDER=console`: emails (with their links) are printed
in the server log instead of being sent.

How it behaves
- "Forgot password?" always gives the same reply, whether or not the address has an account, so it can't be
  used to find out who has signed up. It is rate-limited per IP, and an account gets at most one email a minute.
- The link holds a 256-bit random token. Only its SHA-256 is stored; it works once and expires after
  `PASSWORD_RESET_MINUTES` (30). A new request replaces the previous link.
- Setting the new password signs the account out everywhere else and signs it in on this browser. The token
  is removed from the address bar as soon as the page reads it.
- Demo accounts never get reset emails. Mail is sent in the background; delivery errors go to the server log.

## Google sign-in

1. Google Cloud Console → **APIs & Services → OAuth consent screen**: set the app name (CodePrism), support
   email and your domain; scopes `openid`, `email`, `profile`.
2. **Credentials → Create credentials → OAuth client ID → Web application.**
   Authorised redirect URI: `https://<your-site>/auth/google/callback` (locally:
   `http://127.0.0.1:8000/auth/google/callback`).
3. Add to `.env`: `GOOGLE_CLIENT_ID=...apps.googleusercontent.com` and `GOOGLE_CLIENT_SECRET=...`, plus
   `PUBLIC_BASE_URL` when the site has a public address. Restart.

How it behaves
- Standard OpenID Connect authorization-code flow (`/auth/google/start` → Google → `/auth/google/callback`)
  with a one-time `state` (cross-site request protection) and `nonce` (replay protection), each valid for
  10 minutes. The ID token is fetched directly from Google's token endpoint with the client secret; audience,
  issuer, expiry, nonce and `email_verified` are all checked.
- First Google sign-in creates an account (no password). If an account with the same, Google-verified email
  already exists, Google is linked to it, so the person keeps their projects.
- Google-only accounts delete themselves by typing DELETE (no password to ask for). Demo addresses can't be
  used with Google.

## Deleting accounts and projects

Account menu → **Delete account…** removes the account, its sessions, reset links and every project it added
(database rows and snapshot folders). Shared projects are never affected. **Delete "project"** removes one of
your own projects. Demo accounts can't be deleted.

## Privacy Policy and Terms of Service

`/privacy` and `/terms` are always reachable, even when signed out, and are linked from the sign-in page, the
account menu and the status bar. Their text lives in [`app/legal.py`](../app/legal.py) and describes what
this codebase actually does: the single `cp_session` cookie, scrypt password hashes, hashed IP rate-limit
counters kept for about two hours, private projects, the AI provider that receives code, the 40-project
limit per account, and deletion.

Before launch, set `LEGAL_ENTITY`, `LEGAL_CONTACT_EMAIL`, `LEGAL_ADDRESS` and `LEGAL_JURISDICTION` in `.env`.
Until then, a "Draft" banner and highlighted placeholders are shown. Have the text reviewed by a lawyer for
your jurisdiction. If you change what the app collects, shares or keeps, update `app/legal.py` to match.
