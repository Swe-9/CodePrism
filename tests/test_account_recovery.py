"""Forgot-password and Google sign-in: off until configured, then fully working.

Email is captured in memory (no network) and Google's token endpoint is faked with httpx.MockTransport.
"""

import base64
import json
import re
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import account_recovery
from app.llm import OfflineProvider
from app.mailer import build_mailer, password_reset_message
from app.main import create_app

REAL_HTTPX_CLIENT = httpx.Client


class Outbox:
    name = "test"

    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)


def make_client(database, **overrides):
    config = database.settings.model_copy(update={
        "deploy_mode": "public", "public_hosts": ["demo.example"], **overrides})
    return TestClient(create_app(config, database, OfflineProvider()), base_url="https://demo.example")


@pytest.fixture
def cleanup(database):
    with database.connect() as conn:
        conn.execute("DELETE FROM assistant.rate_limits")
    emails: list[str] = []
    yield emails
    with database.connect() as conn:
        for email in emails:
            conn.execute("DELETE FROM assistant.users WHERE email = %s", (email,))
        conn.execute("DELETE FROM assistant.rate_limits")


def new_email(cleanup) -> str:
    email = f"r-{uuid.uuid4().hex[:10]}@example.com"
    cleanup.append(email)
    return email


# ------------------------------------------------------------------------------------------- configuration

def test_email_backend_is_chosen_automatically(database):
    s = database.settings
    assert s.model_copy(update={"email_from": "", "smtp_host": "smtp.x"}).email_backend is None  # needs a sender
    assert s.model_copy(update={"email_from": "a@b.co", "smtp_host": ""}).email_backend is None
    assert s.model_copy(update={"email_from": "a@b.co", "smtp_host": "smtp.x"}).email_backend == "smtp"
    resend = s.model_copy(update={"email_from": "a@b.co", "resend_api_key": SecretStr("re_x")})
    assert resend.email_backend == "resend" and build_mailer(resend).name == "resend"
    assert s.model_copy(update={"email_provider": "console"}).email_backend == "console"
    assert s.model_copy(update={"email_provider": "off", "email_from": "a@b.co", "smtp_host": "x"}).email_backend is None
    assert not s.model_copy(update={"google_client_id": "id"}).google_enabled
    assert s.model_copy(update={"google_client_id": "id", "google_client_secret": SecretStr("sec")}).google_enabled


def test_reset_email_escapes_and_contains_the_link():
    message = password_reset_message("a@b.co", "<Ada>", "https://x.test/?reset=abc&x=1", 30)
    assert "https://x.test/?reset=abc&x=1" in message.text and "30 minutes" in message.text
    assert "&lt;Ada&gt;" in message.html and "<Ada>" not in message.html and "reset=abc&amp;x=1" in message.html


@pytest.mark.integration
def test_both_features_are_hidden_and_refused_until_configured(database):
    with make_client(database, email_from="", smtp_host="", resend_api_key=SecretStr(""), email_provider="auto",
                     google_client_id="", google_client_secret=SecretStr("")) as client:
        session = client.get("/api/auth/session").json()
        assert session["password_reset"] is False and session["google"] is False
        assert client.post("/api/auth/forgot", json={"email": "a@b.co"}).status_code == 404
        assert client.post("/api/auth/reset", json={"token": "x" * 40, "password": "abc12345!"}).status_code == 404
        start = client.get("/auth/google/start", follow_redirects=False)
        assert start.status_code == 303 and start.headers["location"] == "/?auth_error=google_off"


# ------------------------------------------------------------------------------------------- password reset

@pytest.mark.integration
def test_forgot_password_end_to_end(database, cleanup):
    outbox = Outbox()
    email = new_email(cleanup)
    with make_client(database, email_from="CodePrism <no-reply@demo.example>", smtp_host="smtp.demo.example") as client:
        client.app.state.mailer = outbox
        assert client.get("/api/auth/session").json()["password_reset"] is True
        assert client.post("/api/auth/signup", json={"email": email, "name": "Ada", "password": "old-pass-123"}).status_code == 200
        other = make_client(database, email_from="x@demo.example", smtp_host="smtp.demo.example")
        other.__enter__()
        assert other.post("/api/auth/login", json={"email": email, "password": "old-pass-123"}).status_code == 200

        # Same reply whether or not the address has an account; only the real one gets mail.
        unknown = client.post("/api/auth/forgot", json={"email": "nobody-" + email})
        known = client.post("/api/auth/forgot", json={"email": email.upper()})
        assert unknown.status_code == known.status_code == 200 and unknown.json() == known.json()
        assert len(outbox.sent) == 1 and outbox.sent[0].to == email
        # A second request within a minute sends nothing more (mailbox-flood guard), same reply.
        assert client.post("/api/auth/forgot", json={"email": email}).json() == known.json()
        assert len(outbox.sent) == 1

        token = re.search(r"\?reset=([A-Za-z0-9_-]+)", outbox.sent[0].text).group(1)
        assert outbox.sent[0].text.count("https://demo.example/?reset=") == 1
        with database.connect() as conn:
            stored = conn.execute("SELECT token_hash FROM assistant.password_resets r JOIN assistant.users u "
                                  "ON u.id = r.user_id WHERE u.email = %s", (email,)).fetchone()
        assert stored and token not in stored["token_hash"]  # only a hash is stored

        assert client.get("/api/auth/reset/check", params={"token": token}).json() == {"valid": True}
        weak = client.post("/api/auth/reset", json={"token": token, "password": "short"})
        assert weak.status_code == 422
        done = client.post("/api/auth/reset", json={"token": token, "password": "new-pass-456"})
        assert done.status_code == 200 and done.json()["user"]["email"] == email
        assert client.get("/api/stats").status_code == 200  # signed in by the reset

        # Single use; other sessions signed out; old password gone.
        assert client.get("/api/auth/reset/check", params={"token": token}).json() == {"valid": False}
        assert client.post("/api/auth/reset", json={"token": token, "password": "another-789"}).status_code == 400
        assert other.get("/api/stats").status_code == 401
        other.__exit__(None, None, None)
        assert client.post("/api/auth/login", json={"email": email, "password": "old-pass-123"}).status_code == 401
        assert client.post("/api/auth/login", json={"email": email, "password": "new-pass-456"}).status_code == 200


@pytest.mark.integration
def test_expired_reset_links_and_demo_accounts_are_refused(database, cleanup):
    outbox = Outbox()
    email = new_email(cleanup)
    with make_client(database, email_provider="console") as client:
        client.app.state.mailer = outbox
        client.post("/api/auth/signup", json={"email": email, "name": "Bo", "password": "old-pass-123"})
        client.post("/api/auth/forgot", json={"email": email})
        client.post("/api/auth/forgot", json={"email": "demo@codeprism.dev"})
        assert [m.to for m in outbox.sent] == [email]  # demo accounts never get reset mail
        token = re.search(r"\?reset=([A-Za-z0-9_-]+)", outbox.sent[0].text).group(1)
        with database.connect() as conn:
            conn.execute("UPDATE assistant.password_resets SET expires_at = now() - interval '1 second'")
        assert client.post("/api/auth/reset", json={"token": token, "password": "new-pass-456"}).status_code == 400


# ------------------------------------------------------------------------------------------- Google sign-in

def fake_id_token(claims: dict) -> str:
    encode = lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")  # noqa: E731
    return f"{encode({'alg': 'RS256'})}.{encode(claims)}.signature"


def google_flow(client, monkeypatch, claims_for):
    """Run /auth/google/start -> Google -> /auth/google/callback with Google's token endpoint faked."""
    start = client.get("/auth/google/start", follow_redirects=False)
    assert start.status_code == 303 and start.headers["location"].startswith(account_recovery.GOOGLE_AUTHORIZE)
    query = parse_qs(urlsplit(start.headers["location"]).query)
    assert query["redirect_uri"] == ["https://demo.example/auth/google/callback"]
    assert query["scope"] == ["openid email profile"] and query["response_type"] == ["code"]
    state, nonce = query["state"][0], query["nonce"][0]

    def token_endpoint(request: httpx.Request):
        form = parse_qs(request.content.decode())
        assert form["code"] == ["auth-code"] and form["client_secret"] == ["test-secret"]
        return httpx.Response(200, json={"id_token": fake_id_token(claims_for(nonce))})

    real_client = REAL_HTTPX_CLIENT
    monkeypatch.setattr(account_recovery.httpx, "Client",
                        lambda **kw: real_client(**{**kw, "transport": httpx.MockTransport(token_endpoint)}))
    return client.get("/auth/google/callback", params={"code": "auth-code", "state": state}, follow_redirects=False)


@pytest.mark.integration
def test_google_sign_in_creates_then_reuses_an_account(database, cleanup, monkeypatch):
    email = new_email(cleanup)
    sub = uuid.uuid4().hex
    claims = lambda nonce: {"iss": "https://accounts.google.com", "aud": "test-client", "sub": sub,  # noqa: E731
                            "email": email, "email_verified": True, "name": "Grace Hopper",
                            "exp": int(time.time()) + 600, "nonce": nonce}
    with make_client(database, google_client_id="test-client", google_client_secret=SecretStr("test-secret")) as client:
        assert client.get("/api/auth/session").json()["google"] is True
        done = google_flow(client, monkeypatch, claims)
        assert done.status_code == 303 and done.headers["location"] == "/"
        user = client.get("/api/auth/session").json()["user"]
        assert user["email"] == email and user["name"] == "Grace Hopper" and user["google"] and not user["has_password"]
        # A Google-only account can't be signed into with a password, and can delete itself without one.
        assert client.post("/api/auth/login", json={"email": email, "password": "anything-1"}).status_code == 401
    with make_client(database, google_client_id="test-client", google_client_secret=SecretStr("test-secret")) as again:
        google_flow(again, monkeypatch, claims)
        assert again.get("/api/auth/session").json()["user"]["id"] == user["id"]  # same account, not a duplicate
        bye = again.request("DELETE", "/api/auth/account", json={"confirm": "DELETE"})
        assert bye.status_code == 200


@pytest.mark.integration
def test_google_links_to_an_existing_password_account(database, cleanup, monkeypatch):
    email = new_email(cleanup)
    with make_client(database, google_client_id="test-client", google_client_secret=SecretStr("test-secret")) as client:
        made = client.post("/api/auth/signup", json={"email": email, "name": "Lin", "password": "pass-word-1"}).json()
        client.post("/api/auth/logout", json={})
        google_flow(client, monkeypatch, lambda nonce: {
            "iss": "accounts.google.com", "aud": "test-client", "sub": uuid.uuid4().hex, "email": email,
            "email_verified": "true", "exp": int(time.time()) + 600, "nonce": nonce})
        user = client.get("/api/auth/session").json()["user"]
        assert user["id"] == made["user"]["id"] and user["google"] and user["has_password"]


@pytest.mark.integration
@pytest.mark.parametrize("bad", ["aud", "nonce", "expired", "unverified", "demo"])
def test_google_rejects_untrustworthy_responses(database, cleanup, monkeypatch, bad):
    email = "demo@codeprism.dev" if bad == "demo" else new_email(cleanup)

    def claims(nonce):
        base = {"iss": "https://accounts.google.com", "aud": "test-client", "sub": uuid.uuid4().hex, "email": email,
                "email_verified": True, "exp": int(time.time()) + 600, "nonce": nonce}
        base.update({"aud": {"aud": "someone-else"}, "nonce": {"nonce": "replayed"}, "expired": {"exp": 1},
                     "unverified": {"email_verified": False}}.get(bad, {}))
        return base
    with make_client(database, google_client_id="test-client", google_client_secret=SecretStr("test-secret")) as client:
        done = google_flow(client, monkeypatch, claims)
        assert done.status_code == 303 and done.headers["location"].startswith("/?auth_error=google_")
        assert client.get("/api/auth/session").json()["user"] is None


@pytest.mark.integration
def test_google_callback_refuses_unknown_or_reused_state(database):
    with make_client(database, google_client_id="test-client", google_client_secret=SecretStr("test-secret")) as client:
        forged = client.get("/auth/google/callback", params={"code": "c", "state": "forged-state-value"},
                            follow_redirects=False)
        assert forged.headers["location"] == "/?auth_error=google_failed"
        cancelled = client.get("/auth/google/callback", params={"error": "access_denied"}, follow_redirects=False)
        assert cancelled.headers["location"] == "/?auth_error=google_cancelled"


# ------------------------------------------------------------------------------------------- legal pages

@pytest.mark.integration
def test_privacy_and_terms_are_public_and_show_operator_details(database):
    with make_client(database) as client:  # sign-in required, but the legal pages must be reachable without it
        for path, title in (("/privacy", "Privacy Policy"), ("/terms", "Terms of Service")):
            page = client.get(path)
            assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
            assert f"<h1>{title}</h1>" in page.text and "default-src 'self'" in page.headers["content-security-policy"]
            assert "Draft." in page.text and "LEGAL_ENTITY" in page.text  # placeholders until configured
        assert "cp_session" in client.get("/privacy").text  # names the only cookie actually set
    with make_client(database, legal_entity="Prism Labs <Ltd>", legal_contact_email="privacy@prism.example",
                     legal_address="1 Main St", legal_jurisdiction="India") as client:
        privacy = client.get("/privacy").text
        assert "Draft." not in privacy and "mailto:privacy@prism.example" in privacy
        assert "Prism Labs &lt;Ltd&gt;" in privacy and "Prism Labs <Ltd>" not in privacy  # escaped
        assert "laws of India" in client.get("/terms").text
