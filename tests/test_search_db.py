from unittest.mock import Mock

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.agents.ingestion import ingest_repository
from app.agents.question_answering import ask_codebase
from app.db import Database, DatabaseError
from app.llm import OfflineProvider, ProviderError
from app.main import create_app
from app.models import AnswerDraft, AskRequest, CitedClaim, Perspective
from app.retrieval import ProfileMismatch, RepositoryNotFound

pytestmark = pytest.mark.integration


def prepare(folder, database, name):
    source = (
        'def behavior_target():\n    """Process the order."""\n    return "one"\n\n'
        'def errors_target():\n    """Reject invalid payments."""\n    raise ValueError("declined")\n\n'
        'def architecture_target():\n    """Connect to Redis."""\n    return cache.get("stock")\n'
    )
    (folder / "service.py").write_text(source)
    return ingest_repository(folder, database, OfflineProvider(), name=name)


def deterministic_query_provider():
    vector = np.zeros(1536, dtype=np.float32)
    vector[0] = 1
    provider = OfflineProvider()
    provider.embed_texts = Mock(return_value=[vector])
    return provider, vector


@pytest.mark.parametrize("perspective", list(Perspective))
def test_each_route_searches_only_its_own_vector_column(database, repo_name, tmp_path, perspective):
    summary = prepare(tmp_path, database, repo_name)
    provider, target = deterministic_query_provider()
    other = np.zeros(1536, dtype=np.float32)
    other[1] = 1
    with database.connect() as conn:
        for lens in Perspective:
            conn.execute("""
                UPDATE assistant.code_units
                SET behavior_vector = %s, errors_vector = %s, architecture_vector = %s
                WHERE repository_id = %s AND qualname = %s
            """, (
                target if lens == Perspective.BEHAVIOR else other,
                target if lens == Perspective.ERRORS else other,
                target if lens == Perspective.ARCHITECTURE else other,
                summary.repository_id, f"{lens.value}_target",
            ))
    response = ask_codebase(AskRequest(
        question="Inspect a function", repository=repo_name, perspective=perspective, top_k=1,
    ), database, provider)
    assert response.route.source == "manual"
    assert response.route.vector_column == f"{perspective.value}_vector"
    assert response.hits[0].qualname == f"{perspective.value}_target"
    assert response.hits[0].similarity == pytest.approx(1, abs=1e-5)
    assert response.hits[0].source_verified
    assert response.hits[0].used_for_answer
    assert response.answer.claims[0].citations == ["C1"]
    provider.embed_texts.assert_called_once_with(["Inspect a function"])


def test_missing_or_mismatched_repository_is_rejected_before_model_calls(database, repo_name, tmp_path):
    provider = OfflineProvider()
    provider.route_intent = Mock(side_effect=AssertionError("Must not call the model"))
    provider.embed_texts = Mock(side_effect=AssertionError("Must not embed"))
    request = AskRequest(question="Where is payment declined?", repository=repo_name)
    with pytest.raises(RepositoryNotFound):
        ask_codebase(request, database, provider)
    prepare(tmp_path, database, repo_name)
    provider.profile = provider.profile.model_copy(update={"embedding_model": "different-model"})
    with pytest.raises(ProfileMismatch):
        ask_codebase(request, database, provider)
    provider.route_intent.assert_not_called()
    provider.embed_texts.assert_not_called()


def test_low_similarity_abstains_but_keeps_exact_code_for_inspection(database, repo_name, tmp_path):
    prepare(tmp_path, database, repo_name)
    provider, _ = deterministic_query_provider()
    provider.explain = Mock(side_effect=AssertionError("No synthesis without evidence"))
    config = database.settings.model_copy(update={"offline_min_similarity": 1.0})
    response = ask_codebase(AskRequest(
        question="Something unrelated", repository=repo_name,
    ), Database(config), provider)
    assert response.status == "insufficient_evidence" and response.answer.abstained
    assert response.hits and all(not hit.used_for_answer for hit in response.hits)
    assert all(hit.source_code.startswith("def ") for hit in response.hits)
    assert response.answer.claims == []
    provider.explain.assert_not_called()


def test_invalid_answer_citation_cannot_escape_evidence_set(database, repo_name, tmp_path):
    prepare(tmp_path, database, repo_name)
    provider = OfflineProvider()
    provider.explain = Mock(return_value=AnswerDraft(
        abstained=False, reason="", claims=[CitedClaim(text="Unsupported claim", citations=["C99"])],
    ))
    config = database.settings.model_copy(update={"offline_min_similarity": 0.0})
    with pytest.raises(ProviderError, match="unavailable evidence"):
        ask_codebase(AskRequest(question="Order behavior", repository=repo_name), Database(config), provider)


def test_abstaining_provider_cannot_return_claims_as_answers(database, repo_name, tmp_path):
    prepare(tmp_path, database, repo_name)
    provider = OfflineProvider()
    provider.explain = Mock(return_value=AnswerDraft(
        abstained=True, reason="Not enough evidence", claims=[CitedClaim(text="Do not return", citations=["C1"])],
    ))
    config = database.settings.model_copy(update={"offline_min_similarity": 0.0})
    response = ask_codebase(AskRequest(question="Order behavior", repository=repo_name), Database(config), provider)
    assert response.answer.abstained and response.answer.claims == []


def test_source_integrity_check_rejects_tampered_code(database, repo_name, tmp_path):
    summary = prepare(tmp_path, database, repo_name)
    with database.connect() as conn:
        conn.execute("UPDATE assistant.code_units SET source_code = 'tampered' WHERE repository_id = %s", (summary.repository_id,))
    with pytest.raises(DatabaseError, match="SHA-256"):
        ask_codebase(AskRequest(question="What does this do?", repository=repo_name), database, OfflineProvider())


def test_large_functions_are_not_silently_truncated_for_answering(database, repo_name, tmp_path):
    source = 'def huge():\n    """Large function."""\n' + ''.join(f'    value_{i} = {i}\n' for i in range(100)) + '    return 1\n'
    (tmp_path / "large.py").write_text(source)
    ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    config = database.settings.model_copy(update={"max_answer_context_chars": 1000, "offline_min_similarity": 0.0})
    response = ask_codebase(AskRequest(question="Large function behavior", repository=repo_name), Database(config), OfflineProvider())
    assert response.answer.abstained
    assert response.hits[0].source_code == source
    assert not response.hits[0].used_for_answer


def test_http_ask_exposes_route_citations_and_original_source(database, repo_name, tmp_path):
    prepare(tmp_path, database, repo_name)
    config = database.settings.model_copy(update={"ingest_root": tmp_path, "offline_min_similarity": 0.0})
    with TestClient(create_app(config, Database(config), OfflineProvider())) as client:
        result = client.post("/api/ask", json={
            "question": "Where are invalid payments declined?", "repository": repo_name,
        })
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["route"]["perspective"] == "errors" and data["route"]["vector_column"] == "errors_vector"
        assert data["provider"] == "offline" and data["notice"].startswith("OFFLINE TEST MODE")
        assert data["hits"] and all(hit["source_verified"] for hit in data["hits"])
        known = {hit["citation"] for hit in data["hits"] if hit["used_for_answer"]}
        assert all(citation in known for claim in data["answer"]["claims"] for citation in claim["citations"])
        assert result.headers["cache-control"] == "no-store"
        assert client.post("/api/ask", json={"question": "hi", "repository": repo_name}).status_code == 422
        assert client.post("/api/ask", json={"question": "hello", "repository": "missing-repo"}).status_code == 404
        assert client.post("/api/ask", json={"question": "hello", "repository": repo_name, "perspective": "raw_sql"}).status_code == 422
        assert client.get("/").status_code == 200
        assert "script-src 'self'" in client.get("/").headers["content-security-policy"]
        assert client.get("/static/app.css").status_code == 200


def test_http_profile_mismatch_is_actionable(database, repo_name, tmp_path):
    prepare(tmp_path, database, repo_name)
    provider = OfflineProvider()
    provider.profile = provider.profile.model_copy(update={"embedding_model": "another-space"})
    with TestClient(create_app(database.settings, database, provider)) as client:
        result = client.post("/api/ask", json={"question": "Payment failure", "repository": repo_name})
        assert result.status_code == 409
        assert "Re-ingest" in result.json()["detail"]
