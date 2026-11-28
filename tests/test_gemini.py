import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import numpy as np
import pytest
from google import genai
from google.genai import errors, types

from app.agents.router import route_question
from app.llm import GeminiProvider, OfflineProvider, OpenAIProvider, ProviderError, build_provider
from app.models import AnswerDraft, IntentClassification, Perspective, Perspectives
from app.settings import Settings


def config(**kwargs):
    kwargs.setdefault("gemini_request_interval_seconds", 0)
    return Settings(_env_file=None, gemini_api_key="test-gemini-key", **kwargs)


def completion(payload):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        finish_reason="STOP", content=types.Content(parts=[
            types.Part(text="Not a user-facing answer", thought=True),
            types.Part(text=json.dumps(payload)),
        ]),
    )])


def client():
    return SimpleNamespace(models=SimpleNamespace(generate_content=Mock(), embed_content=Mock()), close=Mock())


def test_gemini_key_takes_priority_and_google_alias_is_supported(monkeypatch):
    sdk = Mock(return_value=client())
    monkeypatch.setattr("app.llm.genai.Client", sdk)
    provider = build_provider(config(openai_api_key="also-configured"))
    assert isinstance(provider, GeminiProvider)
    assert provider.profile.dimensions == 768
    assert sdk.call_args.kwargs["vertexai"] is False
    alias = Settings(_env_file=None, google_api_key="alias-key")
    assert alias.provider_name == "gemini" and alias.gemini_key == "alias-key"
    assert not alias.offline
    provider.close()


def test_blank_keys_keep_existing_offline_and_openai_behavior(monkeypatch):
    assert isinstance(build_provider(Settings(_env_file=None)), OfflineProvider)
    monkeypatch.setattr("app.llm.OpenAI", Mock(return_value=client()))
    settings = Settings(_env_file=None, gemini_api_key=" ", google_api_key=" ", openai_api_key="openai-test")
    assert isinstance(build_provider(settings), OpenAIProvider)


def test_gemini_dimensions_from_dotenv_string_are_accepted(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_EMBEDDING_DIMENSIONS=768\n", encoding="utf-8")
    settings = Settings(_env_file=env_file, gemini_api_key="k")
    assert settings.gemini_embedding_dimensions == 768
    assert settings.provider_name == "gemini"
    with pytest.raises(ValueError):
        Settings(_env_file=None, gemini_embedding_dimensions="1000")


def test_gemini_generates_three_validated_perspectives_and_source_is_not_embedded(unit):
    fake = client()
    payload = {"behavior": "Read a user.", "errors": "Reject missing ID.", "architecture": "Uses an injected database."}
    fake.models.generate_content.return_value = completion(payload)
    provider = GeminiProvider(config(), fake)
    result = provider.generate_perspectives(unit)
    assert result == Perspectives(**payload)
    request = fake.models.generate_content.call_args.kwargs
    assert json.loads(request["contents"])["source_code"] == unit.source_code
    assert request["config"].response_json_schema == Perspectives.model_json_schema()
    assert request["config"].response_mime_type == "application/json"
    fake.models.embed_content.return_value = types.EmbedContentResponse(embeddings=[
        types.ContentEmbedding(values=[1.0] * 768) for _ in range(3)
    ])
    vectors = provider.embed_texts(result.ordered_texts())
    request = fake.models.embed_content.call_args.kwargs
    assert request["contents"] == result.ordered_texts() and unit.source_code not in request["contents"]
    assert request["config"].task_type == "RETRIEVAL_DOCUMENT"
    assert request["config"].output_dimensionality == 768
    assert all(v.shape == (768,) and np.isclose(np.linalg.norm(v), 1) for v in vectors)


def test_gemini_query_uses_query_task_not_document_task():
    fake = client()
    fake.models.embed_content.return_value = types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=[1.0] * 768)])
    provider = GeminiProvider(config(), fake)
    assert provider.embed_query("Which cache stores sessions?").shape == (768,)
    assert fake.models.embed_content.call_args.kwargs["config"].task_type == "RETRIEVAL_QUERY"


def test_gemini_routes_with_its_own_provider_label():
    fake = client()
    payload = dict(perspective="errors", confidence=0.92, reason="Question concerns failures.", ambiguous=False)
    fake.models.generate_content.return_value = completion(payload)
    provider = GeminiProvider(config(), fake)
    route = route_question("What happens if the gateway refuses the payment?", provider)
    assert route.source == "gemini" and route.vector_column == "errors_vector"
    assert fake.models.generate_content.call_args.kwargs["config"].response_json_schema == IntentClassification.model_json_schema()
    fake.models.generate_content.return_value = completion(dict(abstained=True, reason="No evidence.", claims=[]))
    assert provider.explain("question", Perspective.ERRORS, []).abstained
    assert fake.models.generate_content.call_args.kwargs["config"].response_json_schema == AnswerDraft.model_json_schema()


@pytest.mark.parametrize("code", [400, 401, 403, 404, 429, 503])
def test_gemini_errors_are_sanitized_and_never_fall_back(code, unit):
    fake = client()
    fake.models.generate_content.side_effect = errors.APIError(code, {"error": {"message": "SECRET-KEY-OR-SOURCE"}})
    with pytest.raises(ProviderError) as captured:
        GeminiProvider(config(), fake).generate_perspectives(unit)
    assert "SECRET-KEY-OR-SOURCE" not in str(captured.value)
    assert "No offline/OpenAI fallback" in str(captured.value)


def test_gemini_overload_and_timeout_are_reported_distinctly(unit):
    fake = client()
    fake.models.generate_content.side_effect = errors.ServerError(503, {"error": {"message": "high demand", "status": "UNAVAILABLE"}})
    with pytest.raises(ProviderError, match="overloaded.*503") as captured:
        GeminiProvider(config(), fake).generate_perspectives(unit)
    assert Settings.model_fields["gemini_chat_model"].default in str(captured.value)
    fake.models.generate_content.side_effect = httpx.ReadTimeout("slow")
    with pytest.raises(ProviderError, match="did not respond"):
        GeminiProvider(config(), fake).generate_perspectives(unit)


def test_gemini_sdk_retries_overload_and_timeouts():
    retry = GeminiProvider(config())  # Real SDK client; no request is made.
    try:
        options = retry.client._api_client._http_options.retry_options
        assert options.attempts >= 4 and 503 in options.http_status_codes and 408 in options.http_status_codes
        assert retry.client._api_client._http_options.timeout >= 60_000
    finally:
        retry.close()


@pytest.mark.parametrize("response", [
    types.GenerateContentResponse(candidates=[]),
    types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="MAX_TOKENS")]),
    completion({"behavior": "only one field"}),
])
def test_gemini_refusals_incomplete_or_invalid_json_are_rejected(response, unit):
    fake = client()
    fake.models.generate_content.return_value = response
    with pytest.raises(ProviderError):
        GeminiProvider(config(), fake).generate_perspectives(unit)


@pytest.mark.parametrize("values", [[], [0.0] * 768, [1.0] * 1536, [float("nan")] * 768])
def test_gemini_rejects_wrong_dimensions_and_bad_vectors(values):
    fake = client()
    fake.models.embed_content.return_value = types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=values)])
    with pytest.raises(ProviderError):
        GeminiProvider(config(), fake).embed_query("question")


def test_gemini_batches_embeddings_and_validates_count():
    fake = client()
    fake.models.embed_content.side_effect = lambda **kwargs: types.EmbedContentResponse(embeddings=[
        types.ContentEmbedding(values=[1.0] * 768) for _ in kwargs["contents"]
    ])
    provider = GeminiProvider(config(), fake)
    assert len(provider.embed_texts(["text"] * 36)) == 36
    assert [len(c.kwargs["contents"]) for c in fake.models.embed_content.call_args_list] == [32, 4]
    fake.models.embed_content.side_effect = None
    fake.models.embed_content.return_value = types.EmbedContentResponse(embeddings=[])
    with pytest.raises(ProviderError):
        provider.embed_query("question")


def test_official_sdk_embedding_wire_contract_without_network():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"embeddings": [{"values": [1.0] * 768}]})

    transport = httpx.Client(transport=httpx.MockTransport(handle))
    sdk = genai.Client(api_key="test-key", vertexai=False, http_options=types.HttpOptions(httpx_client=transport))
    provider = GeminiProvider(config(), sdk)
    try:
        provider.embed_query("question")
        request = requests[0]
        assert "generativelanguage.googleapis.com" == request.url.host
        assert "key=" not in str(request.url)
        body = json.loads(request.content)
        item = body["requests"][0]
        # The SDK owns REST field placement/version compatibility.
        serialized = json.dumps(item)
        assert "RETRIEVAL_QUERY" in serialized and "768" in serialized
    finally:
        provider.close()
        transport.close()


def fake_clock(monkeypatch):
    clock, sleeps = [1000.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("app.llm.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.llm.time.sleep", sleep)
    return clock, sleeps


def test_gemini_pacing_allows_bursts_then_waits_for_the_rolling_minute(monkeypatch):
    clock, sleeps = fake_clock(monkeypatch)
    provider = GeminiProvider(config(gemini_chat_requests_per_minute=3), client())
    model = provider.profile.annotation_model
    for _ in range(3):
        provider._pace(model)
    assert sleeps == []  # Within the per-minute budget: no artificial delay.
    clock[0] += 10
    provider._pace(model)
    assert sleeps == [pytest.approx(50)]  # Waits only until the oldest request leaves the window.
    provider._pace(provider.profile.embedding_model)
    assert len(sleeps) == 1  # Separate per-model budget.


def test_optional_minimum_interval_is_still_honored(monkeypatch):
    _, sleeps = fake_clock(monkeypatch)
    provider = GeminiProvider(config(gemini_request_interval_seconds=2), client())
    provider._pace("m")
    provider._pace("m")
    assert sleeps == [pytest.approx(2)]


def overloaded():
    return errors.ServerError(503, {"error": {"message": "high demand", "status": "UNAVAILABLE"}})


def test_questions_fail_over_to_backup_chat_model_and_report_it():
    fake = client()
    payload = dict(perspective="errors", confidence=0.9, reason="Failures.", ambiguous=False)
    fake.models.generate_content.side_effect = [overloaded(), completion(payload)]
    provider = GeminiProvider(config(gemini_fallback_chat_models="backup-lite"), fake)
    assert provider.route_intent("What fails?").perspective == Perspective.ERRORS
    models = [call.kwargs["model"] for call in fake.models.generate_content.call_args_list]
    assert models == [provider.profile.annotation_model, "backup-lite"]
    options = fake.models.generate_content.call_args.kwargs["config"].http_options
    assert options.retry_options.attempts == 2 and options.timeout == 20_000  # Short interactive retries.
    assert provider.consume_used_models() == ["backup-lite"]
    assert provider.consume_used_models() == []


def test_non_transient_errors_and_ingestion_never_switch_models(unit):
    fake = client()
    fake.models.generate_content.side_effect = errors.ClientError(401, {"error": {"message": "bad key"}})
    provider = GeminiProvider(config(gemini_fallback_chat_models="backup-lite"), fake)
    with pytest.raises(ProviderError, match="rejected the key"):
        provider.route_intent("question")
    assert fake.models.generate_content.call_count == 1
    fake.models.generate_content.reset_mock()
    fake.models.generate_content.side_effect = overloaded()
    with pytest.raises(ProviderError, match="overloaded"):
        provider.generate_perspectives(unit)
    # Stored annotations must come from one model: no failover, default patient client retries.
    assert [c.kwargs["model"] for c in fake.models.generate_content.call_args_list] == [provider.profile.annotation_model]
    assert fake.models.generate_content.call_args.kwargs["config"].http_options is None
