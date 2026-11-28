import os
import shutil
from uuid import uuid4

import pytest

from app.db import Database
from app.parsing import parse_python
from app.settings import Settings


@pytest.fixture(autouse=True)
def no_live_provider_keys(monkeypatch):
    # Unit/integration tests must not inherit a real key from the user's .env.
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(name, "")


@pytest.fixture
def unit():
    return parse_python(
        'def lookup_user(user_id, db):\n'
        '    """Read a user from the database, rejecting a missing identifier."""\n'
        '    if not user_id:\n'
        '        raise ValueError("user_id required")\n'
        '    return db.fetchrow("SELECT * FROM users WHERE id = %s", user_id)\n',
        "users.py",
    )[0]


@pytest.fixture
def database():
    if os.environ.get("RUN_DB_TESTS") != "1":
        pytest.skip("Set RUN_DB_TESTS=1 to run real PostgreSQL integration tests.")
    kwargs = {"openai_api_key": ""}
    if os.environ.get("TEST_DATABASE_URL"):
        kwargs["database_url"] = os.environ["TEST_DATABASE_URL"]
    db = Database(Settings(**kwargs))
    db.initialize()
    return db


@pytest.fixture
def repo_name(database):
    name = "test_" + uuid4().hex
    yield name
    # Delete only this test's repositories, never the user's sample/data. Uploads append a random
    # "-xxxxxxxx" suffix to the requested name, so match that exact pattern too.
    with database.connect() as conn:
        conn.execute("DELETE FROM assistant.repositories WHERE name = %s OR name ~ %s",
                     (name, "^" + name + "-[0-9a-f]{8}$"))
    # GitHub-import tests write a snapshot under the private upload folder.
    shutil.rmtree(database.settings.data_dir / "uploads" / "github" / name, ignore_errors=True)
    for folder in (database.settings.data_dir / "uploads").glob(name + "-*"):
        shutil.rmtree(folder, ignore_errors=True)
