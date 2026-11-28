"""Intent selection, with an explicit manual override and no SQL from the LLM."""

from app.db import VECTOR_COLUMNS
from app.llm import AnnotationProvider
from app.models import IntentClassification, Perspective, RouteDecision


def route_question(
    question: str, provider: AnnotationProvider, override: Perspective | None = None,
) -> RouteDecision:
    if override is not None:
        perspective = Perspective(override)
        intent = IntentClassification(
            perspective=perspective, confidence=1.0, ambiguous=False,
            reason="You selected this perspective manually; automatic routing was bypassed.",
        )
        source = "manual"
    else:
        intent = IntentClassification.model_validate(provider.route_intent(question))
        source = "rules" if provider.profile.provider == "offline" else provider.profile.provider
    return RouteDecision(
        **intent.model_dump(), source=source, vector_column=VECTOR_COLUMNS[intent.perspective],
    )
