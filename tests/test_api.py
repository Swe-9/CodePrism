from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.llm import OfflineProvider, ProviderError
from app.main import create_app

pytestmark = pytest.mark.integration


def test_health_ingest_list_and_exact_source_inspection(database, repo_name, tmp_path):
    code = 'def hello(name):\n    """Return a greeting."""\n    return {"message": name}\n'
    (tmp_path / "service.py").write_text(code)
    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ready"]
        assert health.json()["configured_provider"] == "offline"
        assert "OPENAI_API_KEY" not in health.text and "app-password" not in health.text
        assert client.get("/docs").status_code == 200
        response = client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name})
        assert response.status_code == 200, response.text
        assert response.json()["vectors_generated"] == 3
        listed = client.get("/api/code-units", params={"repo": repo_name}).json()["items"]
        assert len(listed) == 1
        unit_id = listed[0]["id"]
        unit = client.get(f"/api/code-units/{unit_id}").json()
        assert unit["source_code"] == code
        assert unit["source_verified"] is True
        assert set(unit["annotations"]) == {"behavior", "errors", "architecture"}
        assert all(annotation["dimensions"] == 1536 for annotation in unit["annotations"].values())
        assert all("vector" not in annotation for annotation in unit["annotations"].values())
        full = client.get(f"/api/code-units/{unit_id}", params={"include_vectors": "true"}).json()
        assert all(len(annotation["vector"]) == 1536 for annotation in full["annotations"].values())
        repeated = client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name}).json()
        assert repeated["skipped"] == 1 and repeated["vectors_generated"] == 0
        assert client.get("/api/stats").status_code == 200
        assert client.get(f"/api/code-units/{uuid4()}").status_code == 404
        assert client.get("/api/code-units/not-a-uuid").status_code == 422
        assert client.get("/api/code-units?limit=201").status_code == 422


def test_http_ingestion_rejects_path_escape_and_parse_failure(database, repo_name, tmp_path):
    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        assert client.post("/api/ingest", json={"folder": str(tmp_path.parent), "name": repo_name}).status_code == 403
        assert client.post("/api/ingest", json={"folder": "/etc", "name": repo_name}).status_code == 403
        github = client.post("/api/ingest", json={"folder": "https://github.com/pallets/click", "name": repo_name})
        assert github.status_code == 400 and "GitHub URL" in github.json()["detail"]
        (tmp_path / "bad.py").write_text("def broken(:\n")
        result = client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name})
        assert result.status_code == 400
        assert "no code snapshot was changed" in result.json()["detail"]
        assert client.post("/api/ingest", json={"folder": str(tmp_path), "name": "bad/name"}).status_code == 422
        assert client.get("/api/health", headers={"host": "untrusted.example"}).status_code == 400


def test_provider_error_is_actionable_without_mock_fallback(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text("def hello(): return 1\n")

    class Failure(OfflineProvider):
        def generate_perspectives(self, unit):
            raise ProviderError("Provider unavailable; no offline fallback was used.")

    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, Failure())) as client:
        response = client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name})
        assert response.status_code == 502
        assert "no offline fallback" in response.json()["detail"]
        assert client.get("/api/code-units", params={"repo": repo_name}).json()["items"] == []


def test_library_rejects_corrupted_source(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text("def hello(): return 1\n")
    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name}).raise_for_status()
        unit = database.list_units(repo_name)[0]
        with database.connect() as conn:
            conn.execute("UPDATE assistant.code_units SET source_code = 'tampered' WHERE id = %s", (unit["id"],))
        result = client.get(f"/api/code-units/{unit['id']}")
        assert result.status_code == 503
        assert "SHA-256 integrity" in result.json()["detail"]
        assert "tampered" not in result.text
        # Re-ingestion must actually repair integrity failures, not skip a row
        # just because its recorded checksum still matches the original file.
        repaired = client.post("/api/reindex", json={"repository": repo_name})
        assert repaired.status_code == 200 and repaired.json()["updated"] == 1
        restored = client.get(f"/api/code-units/{unit['id']}").json()
        assert restored["source_code"] == "def hello(): return 1\n"
        assert restored["source_verified"] is True
