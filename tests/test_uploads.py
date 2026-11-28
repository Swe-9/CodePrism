import pytest
from fastapi.testclient import TestClient

from app.llm import OfflineProvider
from app.main import create_app
from app.uploads import DirectoryUpload, ingest_upload, validate_upload_path, validate_upload_paths


@pytest.mark.parametrize("path", [
    "../escape.py", "/absolute.py", "a/../../escape.py", "a\\escape.py", "C:/escape.py",
    ".env", "secrets.txt", "config/credentials.json", "id_rsa", "server.pem", "photo.png", "node_modules/x.py", "a//x.py", "a/./x.py", "a/.hidden/x.py", "bad\nname.py",
])
def test_upload_path_rejects_traversal_hidden_and_unsupported_files(path):
    with pytest.raises(ValueError):
        validate_upload_path(path)


def test_nested_python_upload_path_is_supported():
    assert str(validate_upload_path("services/payments.py")) == "services/payments.py"


@pytest.mark.parametrize("paths", [
    ["A.py", "a.py"],
    ["caf\u00e9.py", "cafe\u0301.py"],
    ["x.py", "x.py/child.py"],
    ["x.py/child.py", "x.py"],
    ["Services/a.py", "services/b.py"],
])
def test_colliding_uploads_are_rejected_before_creating_files(paths, tmp_path):
    from app.settings import Settings

    settings = Settings(_env_file=None, data_dir=tmp_path)
    payload = DirectoryUpload(files=[{"path": path, "content": "def f(): return 1\n"} for path in paths])
    with pytest.raises(ValueError, match="conflicting"):
        ingest_upload(payload, None, OfflineProvider(), settings)
    assert list(tmp_path.iterdir()) == []


def test_shared_directory_names_are_not_collisions():
    paths = ["services/auth.py", "services/payments.py"]
    assert [str(path) for path in validate_upload_paths(paths)] == paths


@pytest.mark.integration
def test_browser_folder_upload_is_stored_and_searchable_without_execution(database, tmp_path):
    config = database.settings.model_copy(update={
        "data_dir": tmp_path / "private-data", "ingest_root": tmp_path,
        "offline_min_similarity": 0.0,
    })
    marker = tmp_path / "must-not-execute"
    source = f'from pathlib import Path\nPath({str(marker)!r}).touch()\ndef charge():\n    """Reject a declined payment."""\n    raise ValueError("declined")\n'
    name = None
    try:
        with TestClient(create_app(config, database, OfflineProvider())) as client:
            result = client.post("/api/ingest-upload", json={
                "name": "test-upload", "files": [{"path": "services/payments.py", "content": source}],
            })
            assert result.status_code == 200, result.text
            data = result.json()
            name = data["repository_name"]
            assert name.startswith("test-upload-") and data["created"] == 1 and data["vectors_generated"] == 3
            assert not marker.exists()
            stored = config.data_dir / "uploads" / name / "services" / "payments.py"
            assert stored.read_bytes() == source.encode("utf-8")
            units = client.get("/api/code-units", params={"repo": name}).json()["items"]
            unit = client.get(f"/api/code-units/{units[0]['id']}").json()
            assert unit["source_code"].startswith("def charge")
            assert unit["file_path"] == "services/payments.py"
            reindex = client.post("/api/reindex", json={"repository": name})
            assert reindex.status_code == 200 and reindex.json()["skipped"] == 1
            assert client.post("/api/reindex", json={"repository": "missing"}).status_code == 404
    finally:
        if name is not None:
            with database.connect() as conn:
                conn.execute("DELETE FROM assistant.repositories WHERE name = %s", (name,))


@pytest.mark.integration
def test_upload_api_enforces_paths_duplicates_size_and_python_syntax(database, tmp_path):
    config = database.settings.model_copy(update={
        "data_dir": tmp_path / "private-data", "ingest_root": tmp_path,
        "max_upload_bytes": 1000, "max_source_file_bytes": 900,
    })
    source = "def hello(): return 1\n"
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        for path in ("../escape.py", "/absolute.py", "node_modules/x.py", "credentials.txt"):
            response = client.post("/api/ingest-upload", json={"files": [{"path": path, "content": source}]})
            assert response.status_code == 400
        duplicate = client.post("/api/ingest-upload", json={"files": [
            {"path": "x.py", "content": source}, {"path": "x.py", "content": source},
        ]})
        assert duplicate.status_code == 400 and "duplicate" in duplicate.json()["detail"]
        too_large_file = client.post("/api/ingest-upload", json={"files": [{"path": "x.py", "content": "#" * 901}]})
        assert too_large_file.status_code == 400
        too_large_body = client.post("/api/ingest-upload", content=b"x" * 100000, headers={"Content-Type": "application/json"})
        assert too_large_body.status_code == 413
        invalid = client.post("/api/ingest-upload", json={"files": [{"path": "x.py", "content": "def bad(:\n"}]})
        assert invalid.status_code == 400 and "no code snapshot was changed" in invalid.json()["detail"]
        assert client.post("/api/ingest-upload", json={"files": []}).status_code == 422
        assert client.post("/api/ingest-upload", json={"name": "../bad", "files": [{"path": "x.py", "content": source}]}).status_code == 422
    assert not (tmp_path / "escape.py").exists()
