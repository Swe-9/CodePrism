"""Public deployment (DEPLOY_MODE=public): batched annotation, stored analysis files, per-visitor keys,
friendly quota errors, rate limits, function caps and guards that do not apply to a local install."""

import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.ingestion import annotate, batches
from app.insights import build_insights
from app.llm import GeminiProvider, OfflineProvider, ProviderError
from app.main import create_app
from app.models import BatchItem, BatchPerspectives, Perspectives
from app.orm import analysis_files, orm_tables
from app.parsing import parse_python
from app.public import KEY_PATTERN, provider_for

VISITOR_KEY = "AIza" + "B" * 35


def code_units(count):
    source = "".join(f"def fn_{i}(x):\n    return x + {i}\n\n" for i in range(count))
    return parse_python(source, "many.py")


# ---------------------------------------------------------------- batching

def test_batches_respect_size_and_character_budget():
    units = code_units(23)
    assert [len(group) for group in batches(units, size=10)] == [10, 10, 3]
    # A budget that fits exactly two units forces pairs, whatever the units' real size.
    per_unit = max(len(unit.source_code) + len(unit.context_text) for unit in units)
    assert [len(group) for group in batches(units, size=10, max_chars=2 * per_unit)] == [2] * 11 + [1]


class FakeGemini:
    """generate_batch from GeminiProvider over a scripted _structured(), so no network is used."""

    generate_batch = GeminiProvider.generate_batch

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def _structured(self, system, payload, model, max_tokens, **kw):
        self.calls.append(len(payload.get("units", [payload])))
        return self.reply(payload) if callable(self.reply) else self.reply

    def generate_perspectives(self, unit):
        self.calls.append(1)
        return Perspectives(behavior=f"single {unit.qualname}", errors="e", architecture="a")


def batch_reply(payload):
    return BatchPerspectives(items=[
        BatchItem(id=item["id"], behavior=f"batch {item['function']}", errors="e", architecture="a")
        for item in payload["units"]])


def test_batch_returns_one_result_per_unit_in_order():
    provider = FakeGemini(batch_reply)
    units = code_units(4)
    results = provider.generate_batch(units)
    assert [r.behavior for r in results] == [f"batch fn_{i}" for i in range(4)]
    assert provider.calls == [4]  # one model call for four units


def test_reordered_or_partial_batch_falls_back_to_one_call_per_unit():
    def reordered(payload):
        items = batch_reply(payload).items
        return BatchPerspectives(items=list(reversed(items)))
    provider = FakeGemini(reordered)
    results = provider.generate_batch(code_units(3))
    assert [r.behavior for r in results] == ["single fn_0", "single fn_1", "single fn_2"]
    assert provider.calls == [3, 1, 1, 1]


def test_quota_error_is_not_retried_per_unit():
    def quota(payload):
        error = ProviderError("quota")
        error.quota = error.transient = True
        raise error
    provider = FakeGemini(quota)
    with pytest.raises(ProviderError):
        provider.generate_batch(code_units(5))
    assert provider.calls == [5]  # no five extra calls burning the same exhausted quota


def test_annotate_keeps_order_across_parallel_batches():
    provider = FakeGemini(batch_reply)
    units = code_units(25)
    results = annotate(provider, units, workers=4, batched=True)
    assert [r.behavior for r in results] == [f"batch fn_{i}" for i in range(25)]


# ---------------------------------------------------------------- stored analysis files

def test_analysis_uses_stored_files_when_the_snapshot_folder_is_gone(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy.orm import declarative_base\nBase = declarative_base()\n"
        "class User(Base):\n    __tablename__ = 'users'\n")
    (tmp_path / "requirements.txt").write_text("sqlalchemy\npsycopg2\n")
    (tmp_path / "api.py").write_text(
        "from models import User\ndef get_user(db, uid):\n    return db.query(User).get(uid)\n")
    files = analysis_files(tmp_path)
    assert set(files) == {"models.py", "requirements.txt"}
    assert orm_tables(tmp_path) == orm_tables(files) == {"User": "users"}

    from app.parsing import parse_repository
    parsed = parse_repository(tmp_path)
    provider = OfflineProvider()
    units = []
    for unit in parsed.units:
        notes = provider.generate_perspectives(unit)
        units.append({**unit.model_dump(exclude={"facts"}), "id": uuid.uuid4(), "architecture_text": notes.architecture,
                      "errors_text": notes.errors, "behavior_text": notes.behavior})
    base = {"id": uuid.uuid4(), "name": "x", "active_profile_id": "p", "last_ingested_at": datetime.now(UTC),
            "provider": "offline", "annotation_model": "m"}
    on_disk = build_insights({**base, "root_path": str(tmp_path)}, units, Path("/tmp/none"))
    stored = build_insights({**base, "root_path": "/gone/snapshot", "files": files}, units, Path("/tmp/none"))
    assert "table:users" in on_disk["_context"]["nodes"] and "table:users" in stored["_context"]["nodes"]
    assert on_disk["graph"]["stats"] == stored["graph"]["stats"]


# ---------------------------------------------------------------- per-visitor key

def test_visitor_key_pattern():
    assert KEY_PATTERN.fullmatch(VISITOR_KEY)
    assert not KEY_PATTERN.fullmatch("sk-not-a-gemini-key")


class Req:
    def __init__(self, headers, provider):
        self.headers = headers
        self.app = type("App", (), {"state": type("S", (), {"provider": provider})()})()


def test_provider_for_uses_server_key_by_default_and_visitor_key_when_sent(database):
    server = OfflineProvider()
    config = database.settings.model_copy(update={"gemini_api_key": ""})
    assert provider_for(Req({}, server), config) is server
    own = provider_for(Req({"x-gemini-key": VISITOR_KEY}, server), config)
    assert isinstance(own, GeminiProvider) and own is not server
    assert provider_for(Req({"x-gemini-key": VISITOR_KEY}, server), config) is own  # cached per key hash
    with pytest.raises(Exception) as bad:
        provider_for(Req({"x-gemini-key": "nope"}, server), config)
    assert getattr(bad.value, "status_code", None) == 400


# ---------------------------------------------------------------- public-mode HTTP behaviour

pytestmark_db = pytest.mark.integration


def public_client(database, tmp_path, provider=None, **overrides):
    config = database.settings.model_copy(update={
        "deploy_mode": "public", "ingest_root": tmp_path, "data_dir": database.settings.data_dir,
        "public_hosts": ["demo.example"], **overrides})
    return TestClient(create_app(config, database, provider or OfflineProvider()), base_url="https://demo.example")


def sign_up(client, database, created: list) -> str:
    """Create a throwaway account and sign the client in. Its id is recorded for cleanup."""
    email = f"t-{uuid.uuid4().hex[:12]}@example.com"
    response = client.post("/api/auth/signup", json={"email": email, "name": "Test User", "password": "correct-horse-9"})
    assert response.status_code == 200, response.text
    created.append(response.json()["user"]["id"])
    return email


@pytest.fixture
def accounts(database):
    """Account ids created by a test; deleting them cascades to their sessions and private projects."""
    # Every test client shares one test IP, so start each test with fresh rate-limit windows.
    with database.connect() as conn:
        conn.execute("DELETE FROM assistant.rate_limits")
    created: list = []
    yield created
    with database.connect() as conn:
        for user_id in created:
            conn.execute("DELETE FROM assistant.users WHERE id = %s", (user_id,))
            # Their private snapshots live under per-account folders; remove those too.
            for folder in ("users", "github/users"):
                shutil.rmtree(database.settings.data_dir / "uploads" / folder / str(user_id), ignore_errors=True)
        conn.execute("DELETE FROM assistant.rate_limits")


@pytest.mark.integration
def test_public_mode_disables_server_folders_and_reindex(database, repo_name, tmp_path, accounts):
    (tmp_path / "service.py").write_text("def hello():\n    return 1\n")
    with public_client(database, tmp_path) as client:
        health = client.get("/api/health").json()
        assert health["deploy_mode"] == "public" and health["local_folders"] is False and health["max_functions"] == 50
        sign_up(client, database, accounts)
        assert client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name}).status_code == 403
        assert client.post("/api/reindex", json={"repository": "sample_repo"}).status_code == 403


@pytest.mark.integration
def test_public_upload_is_capped_and_stores_analysis_files(database, repo_name, tmp_path, accounts):
    files = [{"path": "many.py", "content": "".join(f"def f{i}():\n    return {i}\n\n" for i in range(6))},
             {"path": "requirements.txt", "content": "sqlalchemy\n"}]
    with public_client(database, tmp_path, public_max_functions=5) as client:
        sign_up(client, database, accounts)
        too_big = client.post("/api/ingest-upload", json={"name": repo_name, "files": files})
        assert too_big.status_code == 409 and "up to 5" in too_big.json()["detail"]
    with public_client(database, tmp_path, public_max_functions=10) as client:
        sign_up(client, database, accounts)
        ok = client.post("/api/ingest-upload", json={"name": repo_name, "files": files})
        assert ok.status_code == 200, ok.text
        name = ok.json()["repository_name"]
    with database.connect() as conn:
        stored = conn.execute("""SELECT f.path FROM assistant.repository_files f
                                 JOIN assistant.repositories r ON r.id = f.repository_id WHERE r.name = %s""",
                              (name,)).fetchall()
    assert [row["path"] for row in stored] == ["requirements.txt"]


@pytest.mark.integration
def test_quota_errors_return_429_with_a_friendly_message(database, repo_name, tmp_path, accounts):
    class OutOfQuota(OfflineProvider):
        def generate_batch(self, units):
            error = ProviderError("quota")
            error.quota = error.transient = True
            raise error

    files = [{"path": "a.py", "content": "def a():\n    return 1\n"}]
    with public_client(database, tmp_path, provider=OutOfQuota()) as client:
        sign_up(client, database, accounts)
        shared = client.post("/api/ingest-upload", json={"name": repo_name, "files": files})
        assert shared.status_code == 429 and shared.json()["quota"] is True
        assert "paste your own free Gemini key" in shared.json()["detail"]


@pytest.mark.integration
def test_rate_limit_is_per_visitor_and_friendly(database, repo_name, tmp_path, accounts):
    with database.connect() as conn:
        conn.execute("DELETE FROM assistant.rate_limits")
    files = [{"path": "a.py", "content": "def a():\n    return 1\n"}]
    with public_client(database, tmp_path, public_imports_per_hour=1) as client:
        sign_up(client, database, accounts)
        first = client.post("/api/ingest-upload", json={"name": repo_name, "files": files},
                            headers={"x-forwarded-for": "203.0.113.7"})
        assert first.status_code == 200, first.text
        second = client.post("/api/ingest-upload", json={"name": repo_name, "files": files},
                             headers={"x-forwarded-for": "203.0.113.7"})
        assert second.status_code == 429 and "per hour" in second.json()["detail"]
        other = client.post("/api/ingest-upload", json={"name": repo_name, "files": files},
                            headers={"x-forwarded-for": "198.51.100.9"})
        assert other.status_code == 200
    with database.connect() as conn:
        buckets = [row["bucket"] for row in conn.execute("SELECT bucket FROM assistant.rate_limits").fetchall()]
        conn.execute("DELETE FROM assistant.rate_limits")
    assert not any("203.0.113.7" in bucket for bucket in buckets)  # IPs are hashed, never stored raw
    assert json.dumps(buckets)


@pytest.mark.integration
def test_local_mode_is_unchanged(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text("def hello():\n    return 1\n")
    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        assert client.get("/api/health").json()["deploy_mode"] == "local"
        assert client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name}).status_code == 200
        assert client.get("/api/health", headers={"host": "demo.example"}).status_code == 400


@pytest.mark.integration
def test_https_origin_behind_tls_proxy_is_same_origin_only_in_public_mode(database, tmp_path, accounts):
    """Vercel terminates TLS: the app sees http, the browser sends Origin https://<host>."""
    headers = {"origin": "https://demo.example", "x-forwarded-proto": "https", "host": "demo.example"}
    body = {"question": "What does it do?", "repository": "none-such"}
    with public_client(database, tmp_path) as client:
        sign_up(client, database, accounts)
        # Sent explicitly: the session cookie is Secure, and the request below goes to the http:// app side.
        headers["cookie"] = f"cp_session={client.cookies.get('cp_session')}"
        client.base_url = "http://demo.example"
        allowed = client.post("/api/ask", json=body, headers=headers)
        assert allowed.status_code != 403, allowed.text
        # A valid session cookie sent from another site must still be refused (cross-site request forgery).
        spoofed = client.post("/api/ask", json=body, headers={**headers, "origin": "https://evil.example"})
        assert spoofed.status_code == 403
    # Local mode never trusts X-Forwarded-Proto.
    config = database.settings.model_copy(update={"public_hosts": ["demo.example"]})
    with TestClient(create_app(config, database, OfflineProvider()), base_url="http://demo.example") as client:
        assert client.post("/api/ask", json=body, headers=headers).status_code == 403


# ---------------------------------------------------------------- accounts and project privacy

@pytest.mark.integration
def test_public_site_requires_sign_in_for_all_project_data(database, tmp_path):
    with public_client(database, tmp_path) as client:
        session = client.get("/api/auth/session").json()
        assert session["required"] is True and session["user"] is None and len(session["demo_accounts"]) == 2
        for method, path in [("get", "/api/stats"), ("get", "/api/code-units"), ("get", "/api/repos/sample_repo/graph"),
                             ("get", "/api/repos/sample_repo/summary"), ("get", "/api/repos/sample_repo/playbooks"),
                             ("post", "/api/ask"), ("post", "/api/ingest-upload"), ("post", "/api/ingest-github"),
                             ("post", "/api/repos/sample_repo/simulate"), ("get", f"/api/code-units/{uuid.uuid4()}")]:
            response = getattr(client, method)(path, **({"json": {}} if method == "post" else {}))
            assert response.status_code == 401, (path, response.status_code)
        assert client.get("/api/health").status_code == 200  # the sign-in page still needs health


@pytest.mark.integration
def test_sign_up_sign_in_sign_out_and_bad_passwords(database, tmp_path, accounts):
    with public_client(database, tmp_path) as client:
        email = sign_up(client, database, accounts)
        cookie = client.cookies.get("cp_session")
        assert cookie and len(cookie) >= 40
        with database.connect() as conn:
            stored = conn.execute("SELECT password_hash FROM assistant.users WHERE email = %s", (email,)).fetchone()
            assert stored["password_hash"].startswith("scrypt$") and "correct-horse-9" not in stored["password_hash"]
            assert not conn.execute("SELECT 1 FROM assistant.sessions WHERE token_hash = %s", (cookie,)).fetchone()
        assert client.get("/api/auth/session").json()["user"]["email"] == email
        assert client.post("/api/auth/signup", json={"email": email, "name": "Again", "password": "another-pass-1"}).status_code == 409
        assert client.post("/api/auth/logout", json={}).status_code == 200
        assert client.get("/api/stats").status_code == 401
        assert client.post("/api/auth/login", json={"email": email, "password": "wrong-password"}).status_code == 401
        assert client.post("/api/auth/login", json={"email": email.upper(), "password": "correct-horse-9"}).status_code == 200
        assert client.get("/api/stats").status_code == 200
        weak = client.post("/api/auth/signup", json={"email": "x" + email, "name": "W", "password": "short"})
        assert weak.status_code == 422


@pytest.mark.integration
def test_demo_accounts_sign_in_and_see_shared_projects(database, tmp_path):
    with public_client(database, tmp_path) as client:
        assert client.post("/api/auth/demo", json={"account": "demo"}).status_code == 200
        assert client.get("/api/auth/session").json()["user"]["demo"] is True
        names = {repo["name"] for repo in client.get("/api/stats").json()["repositories"]}
    with public_client(database, tmp_path) as other:
        assert other.post("/api/auth/login", json={"email": "reviewer@codeprism.dev", "password": "codeprism-review"}).status_code == 200
        assert {repo["name"] for repo in other.get("/api/stats").json()["repositories"]} >= {
            name for name in names if name}  # shared projects are the same for every account
        assert other.post("/api/auth/login", json={"email": "demo@codeprism.dev", "password": "nope"}).status_code == 401


@pytest.mark.integration
def test_one_accounts_projects_are_invisible_to_every_other_account(database, repo_name, tmp_path, accounts):
    files = [{"path": "private_service.py", "content": "def rotate_token(key):\n    return key[::-1]\n"}]
    with public_client(database, tmp_path) as alice:
        sign_up(alice, database, accounts)
        upload = alice.post("/api/ingest-upload", json={"name": repo_name, "files": files})
        assert upload.status_code == 200, upload.text
        name = upload.json()["repository_name"]
        unit = alice.get("/api/code-units", params={"repo": name}).json()["items"][0]
        assert any(repo["name"] == name and repo["shared"] is False for repo in alice.get("/api/stats").json()["repositories"])
        assert alice.get(f"/api/repos/{name}/graph").status_code == 200
    with public_client(database, tmp_path) as bob:
        sign_up(bob, database, accounts)
        assert name not in {repo["name"] for repo in bob.get("/api/stats").json()["repositories"]}
        assert bob.get("/api/code-units", params={"repo": name}).json()["items"] == []
        assert all(item["repository"] != name for item in bob.get("/api/code-units", params={"limit": 200}).json()["items"])
        assert bob.get(f"/api/code-units/{unit['id']}").status_code == 404
        assert bob.get(f"/api/code-units/{unit['id']}/xray").status_code == 404
        for path in ("graph", "summary", "playbooks"):
            assert bob.get(f"/api/repos/{name}/{path}").status_code == 404
        assert bob.post(f"/api/repos/{name}/simulate", json={"target": "res:redis"}).status_code == 404
        assert bob.get("/api/resolve-unit", params={"repo": name, "qualname": "rotate_token"}).status_code == 404
        assert bob.post("/api/ask", json={"question": "What does rotate_token do?", "repository": name}).status_code == 404
        # Bob can import a project with the same name without touching Alice's copy.
        mine = bob.post("/api/ingest-upload", json={"name": repo_name, "files": files})
        assert mine.status_code == 200 and mine.json()["repository_id"] != upload.json()["repository_id"]
    with public_client(database, tmp_path) as anonymous:
        assert anonymous.get(f"/api/code-units/{unit['id']}").status_code == 401


@pytest.mark.integration
def test_shared_projects_stay_visible_to_every_account(database, repo_name, tmp_path, accounts):
    """Projects without an owner (the demo and everything imported before accounts) are shared."""
    from app.agents.ingestion import ingest_repository
    (tmp_path / "shared.py").write_text("def shared_helper():\n    return 42\n")
    ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)  # no owner -> shared
    for _ in range(2):
        with public_client(database, tmp_path) as client:
            sign_up(client, database, accounts)
            repos = {repo["name"]: repo for repo in client.get("/api/stats").json()["repositories"]}
            assert repos[repo_name]["shared"] is True
            assert client.get(f"/api/repos/{repo_name}/summary").status_code == 200


def test_password_hashing_is_salted_and_verifies():
    from app.auth import hash_password, verify_password
    first, second = hash_password("s3cret-pass"), hash_password("s3cret-pass")
    assert first != second and first.startswith("scrypt$")
    assert verify_password("s3cret-pass", first) and not verify_password("s3cret-pasS", first)
    assert not verify_password("anything", None)


# ---------------------------------------------------------------- deleting projects and accounts

@pytest.mark.integration
def test_users_can_delete_their_own_projects_but_never_shared_ones(database, repo_name, tmp_path, accounts):
    files = [{"path": "mine.py", "content": "def mine():\n    return 1\n"}]
    with public_client(database, tmp_path) as alice:
        sign_up(alice, database, accounts)
        name = alice.post("/api/ingest-upload", json={"name": repo_name, "files": files}).json()["repository_name"]
        with public_client(database, tmp_path) as bob:
            sign_up(bob, database, accounts)
            assert bob.request("DELETE", f"/api/repos/{name}").status_code == 404  # invisible to Bob
            assert bob.request("DELETE", "/api/repos/sample_repo").status_code in (403, 404)
        assert alice.request("DELETE", "/api/repos/sample_repo").status_code in (403, 404)
        assert alice.request("DELETE", f"/api/repos/{name}").status_code == 200
        assert name not in {r["name"] for r in alice.get("/api/stats").json()["repositories"]}


@pytest.mark.integration
def test_deleting_an_account_removes_its_private_projects_and_signs_out(database, repo_name, tmp_path, accounts):
    files = [{"path": "svc.py", "content": "def svc():\n    return 1\n"}]
    with public_client(database, tmp_path) as client:
        email = sign_up(client, database, accounts)
        user_id = accounts[-1]
        upload = client.post("/api/ingest-upload", json={"name": repo_name, "files": files}).json()
        folder = database.settings.data_dir / "uploads" / "users" / user_id
        assert folder.exists()
        wrong = client.request("DELETE", "/api/auth/account", json={"password": "nope-nope-1", "confirm": "DELETE"})
        assert wrong.status_code == 403
        unconfirmed = client.request("DELETE", "/api/auth/account", json={"password": "correct-horse-9", "confirm": "no"})
        assert unconfirmed.status_code == 422
        done = client.request("DELETE", "/api/auth/account", json={"password": "correct-horse-9", "confirm": "delete"})
        assert done.status_code == 200 and done.json()["deleted_projects"] == [upload["repository_name"]]
        assert client.get("/api/stats").status_code == 401
        assert client.post("/api/auth/login", json={"email": email, "password": "correct-horse-9"}).status_code == 401
    with database.connect() as conn:
        assert not conn.execute("SELECT 1 FROM assistant.users WHERE id = %s", (user_id,)).fetchone()
        assert not conn.execute("SELECT 1 FROM assistant.repositories WHERE id = %s", (upload["repository_id"],)).fetchone()
        assert conn.execute("SELECT 1 FROM assistant.repositories WHERE name = 'sample_repo' AND owner_id IS NULL").fetchone()
    assert not folder.exists()


@pytest.mark.integration
def test_demo_accounts_cannot_be_deleted(database, tmp_path, accounts):
    with public_client(database, tmp_path) as client:
        assert client.post("/api/auth/demo", json={"account": "demo"}).status_code == 200
        response = client.request("DELETE", "/api/auth/account", json={"password": "codeprism-demo", "confirm": "DELETE"})
        assert response.status_code == 403 and "Demo" in response.json()["detail"]
