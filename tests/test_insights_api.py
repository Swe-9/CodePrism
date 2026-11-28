import io
import tarfile

import pytest
from fastapi.testclient import TestClient

from app.llm import OfflineProvider
from app.main import create_app

pytestmark = pytest.mark.integration

SERVICE = '''"""Session service."""
from asyncpg import Connection
from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError


async def get_session(token: str, cache: Redis) -> dict:
    try:
        value = await cache.get(f"session:{token}")
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Session store unavailable") from exc
    if value is None:
        raise HTTPException(status_code=401, detail="Expired")
    return {"token": token}


async def charge(order_id: str, db: Connection, cache: Redis) -> dict:
    await get_session(order_id, cache)
    row = await db.fetchrow("SELECT * FROM payment_table WHERE order_id = $1", order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown order")
    return dict(row)
'''


def test_graph_summary_playbooks_xray_and_share_lookup(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text(SERVICE)
    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        ingested = client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name}).json()
        assert ingested["code_summary"]["counts"]["functions"] == 2
        graph = client.get(f"/api/repos/{repo_name}/graph").json()
        ids = {node["id"]: node for node in graph["nodes"]}
        assert {"res:redis", "res:postgresql", "table:payment_table"} <= set(ids)
        redis_users = {ids[e["source"]]["qualname"] for e in graph["edges"] if e["target"] == "res:redis"}
        assert redis_users == {"get_session", "charge"}
        assert any(e["kind"] == "calls" for e in graph["edges"])
        table_users = {ids[e["source"]]["qualname"] for e in graph["edges"] if e["target"] == "table:payment_table"}
        assert table_users == {"charge"}
        summary = client.get(f"/api/repos/{repo_name}/summary").json()
        assert summary["counts"]["tables"] == 1 and summary["source"]["kind"] == "local"
        books = client.get(f"/api/repos/{repo_name}/playbooks").json()["playbooks"]
        redis = next(book for book in books if book["id"] == "incident:redis")
        assert any("HTTP 503" in text for text in redis["detection"])
        markdown = client.get(f"/api/repos/{repo_name}/playbooks.md", params={"playbook": "incident:redis"})
        assert markdown.status_code == 200 and markdown.text.startswith("## Redis unavailable or slow")
        assert client.get(f"/api/repos/{repo_name}/playbooks.md", params={"playbook": "nope"}).status_code == 404
        found = client.get("/api/resolve-unit", params={"repo": repo_name, "qualname": "charge", "file": "service.py"}).json()
        unit_id = found["items"][0]["id"]
        xray = client.get(f"/api/code-units/{unit_id}/xray").json()
        assert [ref["qualname"] for ref in xray["callees"]] == ["get_session"]
        assert {row["resource"] for row in xray["grounding"]["dependencies"]} >= {"redis", "postgresql"}
        assert set(xray["perspectives"]["lenses"]) == {"behavior", "errors", "architecture"}
        assert client.get("/api/resolve-unit", params={"repo": repo_name, "qualname": "missing"}).status_code == 404
        assert client.get("/api/repos/not-a-repo-xyz/graph").status_code == 404
        assert client.get("/api/repos/bad name/graph").status_code == 422


def archive_bytes():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": "b" * 40}) as tar:
        data = SERVICE.encode()
        info = tarfile.TarInfo("demo-HEAD/svc/service.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_github_import_preview_then_ingest_without_network(database, repo_name, monkeypatch):
    payload = archive_bytes()

    class Response:
        status_code = 200
        headers = {"content-length": str(len(payload))}

        def iter_bytes(self, size):
            yield payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    requested = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def stream(self, method, url, timeout=None):
            requested.append(url)
            return Response()

        def close(self):
            pass

    monkeypatch.setattr("app.github_import.httpx.Client", Client)
    with TestClient(create_app(database.settings, database, OfflineProvider())) as client:
        body = {"url": "https://github.com/demo/demo", "name": repo_name, "dry_run": True}
        preview = client.post("/api/ingest-github", json=body).json()
        assert preview["dry_run"] and preview["report"]["functions"] == 2
        assert preview["source"]["commit"] == "b" * 40
        assert not client.get("/api/code-units", params={"repo": repo_name}).json()["items"]
        result = client.post("/api/ingest-github", json={**body, "dry_run": False, "commit": "b" * 40}).json()
        assert result["created"] == 2 and result["source"]["kind"] == "github"
        assert requested[-1] == "https://codeload.github.com/demo/demo/tar.gz/" + "b" * 40
        again = client.post("/api/ingest-github", json={**body, "dry_run": False}).json()
        assert again["skipped"] == 2 and again["created"] == 0
        assert client.get("/api/stats").json()["repositories"]
        assert client.post("/api/ingest-github", json={"url": "https://example.com/a/b"}).status_code == 400
