"""Accounts and sessions.

- Passwords are hashed with scrypt (Python standard library; N=2**14, r=8, p=1, 16-byte salt) and compared in
  constant time. Plain passwords are never stored or logged.
- A session is a 256-bit random token. The browser holds it in an ``HttpOnly``, ``SameSite=Lax`` cookie
  (``Secure`` on HTTPS); the database stores only its SHA-256, so a database leak cannot be replayed as a login.
- Demo accounts are created on demand with fixed, published credentials. They see the shared demo projects and
  whatever they import themselves, exactly like any other account.

Project privacy is enforced in the queries themselves (``app.db.VISIBLE``); this module only says *who* the
viewer is.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.db import Database

SESSION_COOKIE = "cp_session"
SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}

# Published demo logins (shown on the sign-in page). They cannot change their password or be deleted from the UI.
DEMO_ACCOUNTS = {
    "demo@codeprism.dev": ("Demo User", "codeprism-demo"),
    "reviewer@codeprism.dev": ("Demo Reviewer", "codeprism-review"),
}


class AuthError(HTTPException):
    def __init__(self, detail: str, status_code: int = 401):
        super().__init__(status_code=status_code, detail=detail)


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def normalise_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not EMAIL_RE.fullmatch(value):
            raise ValueError("Enter a valid email address.")
        return value


class SignUp(Credentials):
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=256)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("Enter your name.")
        return value

    @field_validator("password")
    @classmethod
    def strong_enough(cls, value: str) -> str:
        return check_password_strength(value)


def check_password_strength(value: str) -> str:
    """Sign-up and password-reset rule: 8+ characters, not all digits and not all lowercase letters."""
    if len(value) < 8 or value.isdigit() or value.isalpha() and value.lower() == value:
        raise ValueError("Use at least 8 characters, mixing letters with numbers or symbols.")
    return value


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        # Burn comparable time so unknown accounts are not distinguishable by timing.
        hashlib.scrypt(password.encode(), salt=b"0" * 16, **SCRYPT)
        return False
    _, n, r, p, salt, digest = stored.split("$")
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                               dklen=len(bytes.fromhex(digest)))
    return hmac.compare_digest(candidate.hex(), digest)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def public_user(row: dict) -> dict:
    return {"id": str(row["id"]), "email": row["email"], "name": row["display_name"], "demo": row["is_demo"],
            "google": bool(row.get("google_sub")), "has_password": bool(row.get("password_hash"))}


def create_session(database: Database, user_id: UUID) -> str:
    token = secrets.token_urlsafe(32)
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO assistant.sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
            (_token_hash(token), user_id, datetime.now(UTC) + timedelta(days=SESSION_DAYS)),
        )
        conn.execute("UPDATE assistant.users SET last_login_at = now() WHERE id = %s", (user_id,))
        conn.execute("DELETE FROM assistant.sessions WHERE expires_at < now()")
    return token


def end_session(database: Database, token: str | None) -> None:
    if token:
        with database.connect() as conn:
            conn.execute("DELETE FROM assistant.sessions WHERE token_hash = %s", (_token_hash(token),))


def session_user(database: Database, request: Request) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 100:
        return None
    with database.connect() as conn:
        return conn.execute("""
            SELECT u.* FROM assistant.sessions s JOIN assistant.users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > now()
        """, (_token_hash(token),)).fetchone()


def register(database: Database, body: SignUp) -> dict:
    if body.email in DEMO_ACCOUNTS:
        raise AuthError("That address is reserved for the demo account. Use “Try a demo account” instead.", 409)
    with database.connect() as conn:
        existing = conn.execute("SELECT id FROM assistant.users WHERE email = %s", (body.email,)).fetchone()
        if existing:
            raise AuthError("An account with this email already exists. Sign in instead.", 409)
        return conn.execute("""
            INSERT INTO assistant.users (email, display_name, password_hash) VALUES (%s, %s, %s) RETURNING *
        """, (body.email, body.name, hash_password(body.password))).fetchone()


def authenticate(database: Database, body: Credentials) -> dict:
    if body.email in DEMO_ACCOUNTS:
        name, password = DEMO_ACCOUNTS[body.email]
        if not hmac.compare_digest(body.password, password):
            raise AuthError("Incorrect email or password.")
        return ensure_demo_user(database, body.email)
    with database.connect() as conn:
        user = conn.execute("SELECT * FROM assistant.users WHERE email = %s AND NOT is_demo", (body.email,)).fetchone()
    if not verify_password(body.password, user["password_hash"] if user else None):
        raise AuthError("Incorrect email or password.")
    return user


def ensure_demo_user(database: Database, email: str) -> dict:
    name, _ = DEMO_ACCOUNTS[email]
    with database.connect() as conn:
        user = conn.execute("SELECT * FROM assistant.users WHERE email = %s", (email,)).fetchone()
        if user is None:
            user = conn.execute("""
                INSERT INTO assistant.users (email, display_name, is_demo) VALUES (%s, %s, true)
                ON CONFLICT (email) DO UPDATE SET is_demo = true RETURNING *
            """, (email, name)).fetchone()
    return user


class DeleteAccount(BaseModel):
    """Confirmation for deleting an account: the current password, plus the word DELETE typed out."""
    model_config = {"extra": "forbid"}
    password: str = Field(default="", max_length=256)  # not needed for Google-only accounts (no password)
    confirm: str = Field(max_length=20)


def delete_account(database: Database, user: dict, body: DeleteAccount) -> list[str]:
    """Permanently delete ``user``, their sessions and every project they own. Returns the deleted project names.

    Shared projects (no owner) are never touched. Demo accounts are shared by everyone, so they cannot be deleted.
    """
    if user["is_demo"]:
        raise AuthError("Demo accounts are shared and cannot be deleted. Create your own account to try this.", 403)
    if body.confirm.strip().upper() != "DELETE":
        raise AuthError("Type DELETE to confirm.", 422)
    if user["password_hash"] and not verify_password(body.password, user["password_hash"]):
        raise AuthError("That password is not correct.", 403)
    with database.connect() as conn:
        names = [row["name"] for row in conn.execute(
            "SELECT name FROM assistant.repositories WHERE owner_id = %s", (user["id"],)).fetchall()]
        # Sessions and owned repositories (with their code units, files and runs) cascade from the user row.
        conn.execute("DELETE FROM assistant.users WHERE id = %s", (user["id"],))
    return names


def set_session_cookie(response, token: str, secure: bool) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure, path="/",
    )


def clear_session_cookie(response, secure: bool) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=secure)
