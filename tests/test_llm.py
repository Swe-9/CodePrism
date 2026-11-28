import hashlib
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import numpy as np
import pytest
from openai import AuthenticationError
from pydantic import ValidationError

from app.llm import OfflineProvider, OpenAIProvider, ProviderError, build_provider, validate_vectors
from app.models import AnnotationProfile, Perspectives
from app.settings import Settings


@pytest.mark.parametrize("key", ["", " ", "\n\t"])
def test_blank_key_automatically_selects_offline_without_sdk(monkeypatch, key):
    sdk = Mock(side_effect=AssertionError("SDK must not be instantiated"))
    monkeypatch.setattr("app.llm.OpenAI", sdk)
    provider = build_provider(Settings(_env_file=None, openai_api_key=key))
    assert isinstance(provider, OfflineProvider)
    sdk.assert_not_called()


def test_offline_generates_all_three_grounded_texts_and_deterministic_vectors(unit):
    provider = OfflineProvider()
    texts = provider.generate_perspectives(unit)
    assert "Read a user" in texts.behavior
    assert "ValueError" in texts.errors
    assert "db.fetchrow" in texts.architecture
    assert all("Offline test" in text for text in texts.ordered_texts())
    a = provider.embed_texts(texts.ordered_texts())
    b = provider.embed_texts(texts.ordered_texts())
    assert len(a) == 3
    assert all(vector.shape == (1536,) and np.isfinite(vector).all() for vector in a)
    assert all(np.isclose(np.linalg.norm(vector), 1) for vector in a)
    assert all(np.array_equal(x, y) for x, y in zip(a, b, strict=True))
    assert len({hashlib.sha256(vector.tobytes()).hexdigest() for vector in a}) == 3


def test_offline_hashing_is_stable_between_python_processes():
    code = (
        'import hashlib; from app.llm import OfflineProvider; '
        'v=OfflineProvider().embed_texts(["Reads a database and handles HTTP 404"])[0]; '
        'print(hashlib.sha256(v.tobytes()).hexdigest())'
    )
    hashes = []
    for seed in ("1", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        hashes.append(subprocess.check_output([sys.executable, "-c", code], env=env, text=True).strip())
    assert hashes[0] == hashes[1]


def test_profiles_change_when_model_or_prompt_changes():
    profile = OfflineProvider().profile
    assert profile.id == OfflineProvider().profile.id
    assert profile.id != profile.model_copy(update={"embedding_model": "different-model"}).id
    assert profile.id != profile.model_copy(update={"prompt_version": "v2"}).id
    assert profile.id != AnnotationProfile(
        provider="openai", annotation_model="gpt-4o-mini", embedding_model="text-embedding-3-small"
    ).id


@pytest.mark.parametrize("bad", ["", "   "])
def test_perspective_schema_rejects_blank_fields(bad):
    with pytest.raises(ValidationError):
        Perspectives(behavior=bad, errors="No explicit exceptions", architecture="No dependencies")


@pytest.mark.parametrize("vectors,count", [
    ([], 3), ([np.zeros(1536)], 1), ([np.ones(5)], 1),
    ([np.full(1536, np.nan)], 1), ([np.full(1536, np.inf)], 1),
])
def test_embedding_validation_rejects_bad_results(vectors, count):
    with pytest.raises(ProviderError):
        validate_vectors(vectors, count)


def fake_client(perspectives):
    parsed = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=perspectives, refusal=None))])
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=Mock(return_value=parsed))),
        embeddings=SimpleNamespace(create=Mock()), close=Mock(),
    )


def openai_settings():
    return Settings(_env_file=None, openai_api_key="test-placeholder-not-a-real-key")


def test_openai_structured_output_and_three_annotation_only_embedding_inputs(unit):
    perspectives = Perspectives(
        behavior="Reads a user record from PostgreSQL.",
        errors="Rejects a missing identifier with ValueError.",
        architecture="Uses the injected database connection.",
    )
    client = fake_client(perspectives)
    vector = (np.ones(1536) / np.sqrt(1536)).tolist()
    # Deliberately reverse response order: index mapping must be respected.
    client.embeddings.create.return_value = SimpleNamespace(data=[
        SimpleNamespace(index=i, embedding=vector) for i in (2, 0, 1)
    ])
    provider = OpenAIProvider(openai_settings(), client=client)
    generated = provider.generate_perspectives(unit)
    assert generated == perspectives
    result = provider.embed_texts(generated.ordered_texts())
    assert len(result) == 3
    request = client.chat.completions.parse.call_args.kwargs
    assert request["response_format"] is Perspectives
    assert "supporting_context" in request["messages"][1]["content"]
    embedding_request = client.embeddings.create.call_args.kwargs
    assert embedding_request["input"] == perspectives.ordered_texts()
    assert unit.source_code not in embedding_request["input"]
    assert embedding_request["dimensions"] == 1536
    provider.close()
    client.close.assert_called_once()


def test_openai_embedding_batches_and_indices_are_validated():
    client = fake_client(None)
    vector = (np.ones(1536) / np.sqrt(1536)).tolist()
    client.embeddings.create.side_effect = lambda **kwargs: SimpleNamespace(data=[
        SimpleNamespace(index=i, embedding=vector) for i in range(len(kwargs["input"]))
    ])
    provider = OpenAIProvider(openai_settings(), client=client)
    assert len(provider.embed_texts(["Plain English"] * 35)) == 35
    assert [len(call.kwargs["input"]) for call in client.embeddings.create.call_args_list] == [32, 3]
    client.embeddings.create.return_value = SimpleNamespace(data=[
        SimpleNamespace(index=0, embedding=vector), SimpleNamespace(index=0, embedding=vector)
    ])
    client.embeddings.create.side_effect = None
    with pytest.raises(ProviderError, match="missing/duplicate"):
        provider.embed_texts(["one", "two"])


def test_invalid_supplied_key_is_not_silently_replaced_with_offline(unit):
    client = fake_client(None)
    response = httpx.Response(401, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    client.chat.completions.parse.side_effect = AuthenticationError(
        "secret-from-server-must-never-be-logged", response=response, body=None
    )
    provider = OpenAIProvider(openai_settings(), client=client)
    with pytest.raises(ProviderError) as captured:
        provider.generate_perspectives(unit)
    assert "rejected the API key" in str(captured.value)
    assert "No offline fallback" in str(captured.value)
    assert "secret-from-server" not in str(captured.value)
    assert provider.profile.provider == "openai"


@pytest.mark.parametrize("parsed,refusal", [(None, None), (None, "Cannot comply")])
def test_openai_incomplete_response_or_refusal_aborts(unit, parsed, refusal):
    client = fake_client(parsed)
    client.chat.completions.parse.return_value.choices[0].message.refusal = refusal
    with pytest.raises(ProviderError):
        OpenAIProvider(openai_settings(), client=client).generate_perspectives(unit)
