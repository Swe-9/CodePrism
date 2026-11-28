from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.agents.router import route_question
from app.llm import OfflineProvider, OpenAIProvider
from app.models import AnswerDraft, AskRequest, CitedClaim, IntentClassification, Perspective
from app.settings import Settings


@pytest.mark.parametrize("question,expected", [
    ("What does authenticate_user do?", "behavior"),
    ("Describe the order creation flow", "behavior"),
    ("Where is HTTP 402 Payment declined handled?", "errors"),
    ("What happens on gateway timeout and retry?", "errors"),
    ("How are expired sessions rejected?", "errors"),
    ("Which functions connect to Redis cache?", "architecture"),
    ("What external APIs and databases are dependencies?", "architecture"),
])
def test_offline_intent_routing_is_explicit_and_allowlisted(question, expected):
    route = route_question(question, OfflineProvider())
    assert route.perspective.value == expected
    assert route.vector_column == f"{expected}_vector"
    assert route.source == "rules"
    assert route.reason and 0 <= route.confidence <= 1


def test_mixed_failure_and_dependency_intent_is_flagged():
    route = route_question("Which Redis cache exceptions are handled?", OfflineProvider())
    assert route.perspective == Perspective.ERRORS
    assert route.ambiguous
    assert route.confidence < 0.9


def test_manual_override_does_not_call_routing_provider():
    provider = OfflineProvider()
    provider.route_intent = Mock(side_effect=AssertionError("Router should be bypassed"))
    route = route_question("Explain the database error", provider, Perspective.BEHAVIOR)
    assert route.source == "manual" and route.perspective == Perspective.BEHAVIOR
    provider.route_intent.assert_not_called()


@pytest.mark.parametrize("payload", [
    {"question": "  ", "repository": "sample"},
    {"question": "hello", "repository": "bad/name"},
    {"question": "hello", "repository": "sample", "perspective": "source_code; DROP TABLE assistant.code_units"},
    {"question": "hello", "repository": "sample", "top_k": 9},
    {"question": "hello", "repository": "sample", "top_k": 0},
])
def test_bad_question_inputs_are_rejected(payload):
    with pytest.raises(ValidationError):
        AskRequest.model_validate(payload)


def test_openai_router_and_answer_use_validated_schemas():
    intent = IntentClassification(
        perspective=Perspective.ERRORS, confidence=0.91,
        reason="The question asks about timeouts.", ambiguous=False,
    )
    parse = Mock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(parsed=intent, refusal=None)
    )]))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse)))
    settings = Settings(_env_file=None, openai_api_key="mock-key-not-real")
    provider = OpenAIProvider(settings, client=client)
    assert provider.route_intent("Where are timeouts handled?") == intent
    assert parse.call_args.kwargs["response_format"] is IntentClassification
    answer = AnswerDraft(abstained=False, reason="", claims=[CitedClaim(text="It rejects invalid amounts.", citations=["C1"])])
    parse.return_value.choices[0].message.parsed = answer
    assert provider.explain("What happens?", Perspective.ERRORS, []) == answer
    assert parse.call_args.kwargs["response_format"] is AnswerDraft
    assert "untrusted" in parse.call_args.kwargs["messages"][0]["content"]
