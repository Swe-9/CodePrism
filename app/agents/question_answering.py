"""Route -> embed question -> one annotation column -> source-grounded response."""

import time
from concurrent.futures import ThreadPoolExecutor

from app.agents.router import route_question
from app.db import Database
from app.llm import OFFLINE_NOTICE, AnnotationProvider, ProviderError, validate_vectors
from app.models import AnswerDraft, AskRequest, AskResponse
from app.retrieval import repository_for_search, search_code


def ask_codebase(request: AskRequest, database: Database, provider: AnnotationProvider, viewer=None) -> AskResponse:
    started = time.perf_counter()
    profile = provider.profile
    # Do not spend API calls on a missing repo or incompatible vector space.
    repository_for_search(database, request.repository, profile, viewer)
    consume = getattr(provider, "consume_used_models", None)
    if consume:
        consume()  # Discard any stale record on this worker thread.
    # The question embedding does not depend on the route: fetch both concurrently.
    with ThreadPoolExecutor(max_workers=1) as pool:
        embedding = pool.submit(provider.embed_query, request.question)
        route = route_question(request.question, provider, request.perspective)
        query_vector = validate_vectors([embedding.result()], 1, profile.dimensions)[0]
    hits = search_code(
        database, request.repository, profile, route.perspective, query_vector, request.top_k, viewer,
    )
    minimum = (
        database.settings.offline_min_similarity if profile.provider == "offline"
        else database.settings.search_min_similarity
    )
    budget = database.settings.max_answer_context_chars
    used = 0
    eligible = []
    for hit in hits:
        size = len(hit.source_code)
        if hit.similarity >= minimum and used + size <= budget:
            hit.used_for_answer = True
            eligible.append(hit)
            used += size
    if not eligible:
        answer = AnswerDraft(
            abstained=True, claims=[],
            reason=(
                "No retrieved function met the configured similarity/context limit. "
                "Try a more specific question or another perspective. Any matches below are for inspection only."
            ),
        )
    else:
        answer = AnswerDraft.model_validate(provider.explain(request.question, route.perspective, eligible))
        valid_ids = {hit.citation for hit in eligible}
        if any(citation not in valid_ids for claim in answer.claims for citation in claim.citations):
            raise ProviderError("The generated answer cited unavailable evidence. No unsupported answer was returned.")
        if answer.abstained:
            answer.claims = []
        elif not answer.claims:
            raise ProviderError("The generated answer contained no cited claims.")
    cited = {citation for claim in answer.claims for citation in claim.citations}
    for hit in hits:
        hit.used_for_answer = hit.citation in cited
    notice = OFFLINE_NOTICE if profile.provider == "offline" else (
        "Cosine similarity is a ranking score, not answer confidence. "
        "Explanations cite retrieved source; model claims still require developer review."
    )
    substitutes = sorted({model for model in (consume() if consume else []) if model != profile.annotation_model})
    if substitutes:
        notice += (
            f" {profile.annotation_model} was overloaded, so this routing/explanation used "
            f"{', '.join(substitutes)} (same provider; the stored index is unchanged)."
        )
    return AskResponse(
        question=request.question, repository=request.repository, provider=profile.provider,
        profile_id=profile.id, embedding_model=profile.embedding_model, route=route,
        dimensions=profile.dimensions,
        status="insufficient_evidence" if answer.abstained else "answered", answer=answer,
        hits=hits, minimum_similarity=minimum,
        elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
        notice=notice,
    )
