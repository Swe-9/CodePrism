import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.security import LocalAPIMiddleware, origin_key


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(LocalAPIMiddleware)

    @app.post("/api/ingest")
    def ingest(body: dict):
        return {"reached_handler": True}

    @app.get("/api/stats")
    def stats():
        return {"reached_handler": True}

    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize("headers", [
    {"Origin": "https://attacker.example"},
    {"Origin": "null"},
    {"Origin": "http://testserver:8001"},
    {"Origin": "http://testserver@attacker.example"},
    {"Origin": "http://testserver/path"},
    {"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "cross-site"},
])
def test_cross_origin_is_rejected_before_handler(client, headers):
    assert client.post("/api/ingest", json={}, headers=headers).status_code == 403
    assert client.get("/api/stats", headers=headers).status_code == 403


@pytest.mark.parametrize("headers", [
    {},  # CLI/SDK, no browser Origin header.
    {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    {"Origin": "http://testserver:80"},
])
def test_same_origin_and_json_cli_requests_work(client, headers):
    response = client.post("/api/ingest", json={}, headers=headers)
    assert response.status_code == 200 and response.json()["reached_handler"]


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
def test_simple_requests_cannot_trigger_local_api(client, content_type):
    headers = {"Content-Type": content_type} if content_type else {}
    response = client.post("/api/ingest", content=b"{}", headers=headers)
    assert response.status_code == 415


def test_json_charset_is_accepted(client):
    assert client.post("/api/ingest", content=b"{}", headers={
        "Content-Type": "application/json; charset=UTF-8",
    }).status_code == 200


@pytest.mark.parametrize("value", ["null", "file:///x", "http://[broken", "http://x:bad", "https://x#fragment"])
def test_malformed_origins_are_not_trusted(value):
    assert origin_key(value) is None
