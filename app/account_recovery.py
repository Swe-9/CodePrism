"""Forgot-password links and Google sign-in.

Both are off until configured and turn on after a restart:

- Password reset needs an email backend (see ``app.mailer``): ``EMAIL_FROM`` plus ``SMTP_HOST`` or
  ``RESEND_API_KEY``.
- Google sign-in needs ``GOOGLE_CLIENT_ID`` and ``GOOGLE_CLIENT_SECRET`` from a Google Cloud OAuth client.

Security notes
- Reset tokens are 256-bit random values. Only their SHA-256 is stored, they expire after
  ``PASSWORD_RESET_MINUTES`` and work once. Using one signs out every other session of that account.
- "Forgot password" always answers the same way, whether or not the email has an account, so it cannot be
  used to find out who has signed up. It is rate-limited per IP like sign-in.
- Google sign-in uses the OpenID Connect authorization-code flow with a one-time ``state`` (CSRF) and
  ``nonce`` (replay protection). The ID token comes straight from Google's token endpoint over TLS, using
  our client secret, so its claims can be trusted (OpenID Connect Core 3.1.3.7). We still check the
  audience, issuer, expiry, nonce and that Google verified the email.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, Field, field_validator

from app.auth import DEMO_ACCOUNTS, AuthError, check_password_strength, hash_password
from app.db import Database
from app.settings import Settings

GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
OAUTH_STATE_MINUTES = 10


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------------------------------------------------------------------------------------------- password reset

class ForgotPassword(BaseModel):
    model_config = {"extra": "forbid"}
    email: str = Field(min_length=3, max_length=254)


class ResetPassword(BaseModel):
    model_config = {"extra": "forbid"}
    token: str = Field(min_length=20, max_length=100)
    password: str = Field(min_length=8, max_length=256)

    @field_validator("password")
    @classmethod
    def strong(cls, value: str) -> str:
        return check_password_strength(value)  # same rule as sign-up


def start_password_reset(database: Database, settings: Settings, email: str) -> tuple[dict, str] | None:
    """Create a reset token for ``email``, or None when no ordinary account uses it (demo/Google-only included).

    Returns (user, token). The caller emails the link; the plain token is never stored.
    """
    email = email.strip().lower()
    if email in DEMO_ACCOUNTS:
        return None
    with database.connect() as conn:
        user = conn.execute("SELECT * FROM assistant.users WHERE email = %s AND NOT is_demo", (email,)).fetchone()
        if user is None:
            return None
        recent = conn.execute("""
            SELECT 1 FROM assistant.password_resets WHERE user_id = %s AND created_at > now() - interval '1 minute'
        """, (user["id"],)).fetchone()
        if recent:  # stops someone from flooding a mailbox; the visitor still sees the usual reply
            return None
        # One live link per account: a new request replaces older ones.
        conn.execute("DELETE FROM assistant.password_resets WHERE user_id = %s OR expires_at < now()", (user["id"],))
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO assistant.password_resets (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
            (_sha(token), user["id"], datetime.now(UTC) + timedelta(minutes=settings.password_reset_minutes)),
        )
    return user, token


def reset_token_valid(database: Database, token: str) -> bool:
    with database.connect() as conn:
        return conn.execute("""
            SELECT 1 FROM assistant.password_resets
            WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()
        """, (_sha(token),)).fetchone() is not None


def finish_password_reset(database: Database, body: ResetPassword) -> dict:
    """Set the new password, burn the token and sign out every existing session. Returns the user."""
    password = body.password
    with database.connect() as conn:
        row = conn.execute("""
            UPDATE assistant.password_resets SET used_at = now()
            WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()
            RETURNING user_id
        """, (_sha(body.token),)).fetchone()
        if row is None:
            raise AuthError("This reset link has expired or was already used. Ask for a new one.", 400)
        user = conn.execute("""
            UPDATE assistant.users SET password_hash = %s, email_verified = true WHERE id = %s AND NOT is_demo
            RETURNING *
        """, (hash_password(password), row["user_id"])).fetchone()
        if user is None:
            raise AuthError("This reset link has expired or was already used. Ask for a new one.", 400)
        conn.execute("DELETE FROM assistant.sessions WHERE user_id = %s", (user["id"],))
        conn.execute("DELETE FROM assistant.password_resets WHERE user_id = %s", (user["id"],))
    return user


# ---------------------------------------------------------------------------------------------- Google sign-in

def google_authorize_url(database: Database, settings: Settings, redirect_uri: str) -> str:
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    with database.connect() as conn:
        conn.execute("DELETE FROM assistant.oauth_states WHERE created_at < now() - %s * interval '1 minute'",
                     (OAUTH_STATE_MINUTES,))
        conn.execute("INSERT INTO assistant.oauth_states (state_hash, nonce) VALUES (%s, %s)", (_sha(state), nonce))
    return GOOGLE_AUTHORIZE + "?" + urlencode({
        "client_id": settings.google_client_id.strip(), "redirect_uri": redirect_uri, "response_type": "code",
        "scope": "openid email profile", "state": state, "nonce": nonce, "prompt": "select_account",
    })


def _consume_state(database: Database, state: str) -> str:
    with database.connect() as conn:
        row = conn.execute("""
            DELETE FROM assistant.oauth_states
            WHERE state_hash = %s AND created_at > now() - %s * interval '1 minute' RETURNING nonce
        """, (_sha(state), OAUTH_STATE_MINUTES)).fetchone()
    if row is None:
        raise AuthError("That Google sign-in link expired. Please try again.", 400)
    return row["nonce"]


def _decode_id_token(id_token: str) -> dict:
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise AuthError("Google returned an unreadable sign-in response.", 502) from exc


def google_identity(database: Database, settings: Settings, code: str, state: str, redirect_uri: str,
                    client: httpx.Client | None = None) -> dict:
    """Exchange the authorization code and return verified Google claims (sub, email, name)."""
    nonce = _consume_state(database, state)
    http = client or httpx.Client(timeout=15)
    try:
        response = http.post(GOOGLE_TOKEN, data={
            "code": code, "client_id": settings.google_client_id.strip(),
            "client_secret": settings.google_client_secret.get_secret_value().strip(),
            "redirect_uri": redirect_uri, "grant_type": "authorization_code",
        })
    except httpx.HTTPError as exc:
        raise AuthError("Could not reach Google. Please try again.", 502) from exc
    finally:
        if client is None:
            http.close()
    if response.status_code != 200 or "id_token" not in response.json():
        raise AuthError("Google sign-in was not completed. Please try again.", 400)
    claims = _decode_id_token(response.json()["id_token"])
    if (claims.get("aud") != settings.google_client_id.strip() or claims.get("iss") not in GOOGLE_ISSUERS
            or int(claims.get("exp", 0)) < time.time() or claims.get("nonce") != nonce):
        raise AuthError("Google sign-in could not be verified. Please try again.", 400)
    if not claims.get("email") or claims.get("email_verified") not in (True, "true"):
        raise AuthError("Your Google account's email address is not verified.", 400)
    return {"sub": str(claims["sub"]), "email": str(claims["email"]).strip().lower(),
            "name": " ".join(str(claims.get("name") or claims["email"].split("@")[0]).split())[:80]}


def google_user(database: Database, identity: dict) -> dict:
    """Find or create the account for a Google identity.

    - Already linked (same Google ``sub``) → that account.
    - An account with the same email exists → link Google to it. Safe because Google has verified the
      address, which is the same proof a password-reset email gives.
    - Otherwise → a new account with no password (they can add one later through "Forgot password").
    """
    if identity["email"] in DEMO_ACCOUNTS:
        raise AuthError("That address is reserved for a demo account.", 409)
    with database.connect() as conn:
        user = conn.execute("SELECT * FROM assistant.users WHERE google_sub = %s", (identity["sub"],)).fetchone()
        if user:
            return user
        user = conn.execute("SELECT * FROM assistant.users WHERE email = %s", (identity["email"],)).fetchone()
        if user:
            if user["is_demo"]:
                raise AuthError("That address is reserved for a demo account.", 409)
            return conn.execute("""
                UPDATE assistant.users SET google_sub = %s, email_verified = true WHERE id = %s RETURNING *
            """, (identity["sub"], user["id"])).fetchone()
        return conn.execute("""
            INSERT INTO assistant.users (email, display_name, google_sub, email_verified)
            VALUES (%s, %s, %s, true) RETURNING *
        """, (identity["email"], identity["name"] or identity["email"], identity["sub"])).fetchone()
