"""Single-perspective pgvector retrieval with profile isolation and exact source."""

import numpy as np
from psycopg import sql

from app.db import PREFER_OWN, VECTOR_COLUMNS, VISIBLE, Database, DatabaseError
from app.models import AnnotationProfile, CodeEvidence, Perspective, Perspectives, sha256_text
from app.settings import SUPPORTED_VECTOR_DIMENSIONS


class RepositoryNotFound(ValueError):
    pass


class ProfileMismatch(ValueError):
    pass


def repository_for_search(database: Database, name: str, profile: AnnotationProfile, viewer=None) -> dict:
    with database.connect() as conn:
        repository = conn.execute(f"""
            SELECT r.id, r.name, r.active_profile_id, p.provider, p.embedding_model
            FROM assistant.repositories r
            LEFT JOIN assistant.annotation_profiles p ON p.id = r.active_profile_id
            WHERE r.name = %(name)s AND {VISIBLE} {PREFER_OWN}
        """, {"name": name, "viewer": viewer}).fetchone()
    if repository is None:
        raise RepositoryNotFound(f"Repository '{name}' was not found. Ingest it first.")
    if repository["active_profile_id"] != profile.id:
        raise ProfileMismatch(
            f"Repository '{name}' was indexed with a different provider/model/profile. "
            "Re-ingest it with the currently configured provider before asking questions. "
            "Offline, OpenAI and Gemini vector spaces cannot be mixed."
        )
    return repository


def search_code(
    database: Database, name: str, profile: AnnotationProfile,
    perspective: Perspective, query_vector: np.ndarray, top_k: int, viewer=None,
) -> list[CodeEvidence]:
    perspective = Perspective(perspective)
    vector_column = VECTOR_COLUMNS[perspective]
    if profile.dimensions not in SUPPORTED_VECTOR_DIMENSIONS:
        raise ValueError("Unsupported embedding dimensions.")
    if not 1 <= top_k <= 8:
        raise ValueError("top_k must be between 1 and 8.")
    # Check again after external routing/embedding calls in case ingestion switched profiles.
    # The repository id is resolved with the viewer's visibility, so the search below can only ever
    # read units of a project this viewer is allowed to see.
    repository = repository_for_search(database, name, profile, viewer)
    statement = sql.SQL("""
        SELECT c.id, c.file_path, c.qualname, c.language, c.start_line, c.end_line,
               c.source_code, c.source_sha256, c.embedding_dimensions,
               c.behavior_text, c.errors_text, c.architecture_text,
               1 - (c.{vector}::vector({dimensions}) <=> %s) AS similarity
        FROM assistant.code_units c
        JOIN assistant.repositories r ON r.id = c.repository_id
        WHERE c.repository_id = %s AND c.annotation_profile_id = %s AND r.active_profile_id = %s
          AND c.embedding_dimensions = {dimensions}
        ORDER BY c.{vector}::vector({dimensions}) <=> %s LIMIT %s
    """).format(vector=sql.Identifier(vector_column), dimensions=sql.Literal(profile.dimensions))
    with database.connect() as conn:
        rows = conn.execute(statement, (
            query_vector, repository["id"], profile.id, profile.id, query_vector, top_k,
        )).fetchall()
    if not rows:
        repository_for_search(database, name, profile, viewer)
    evidence = []
    for index, row in enumerate(rows, 1):
        if sha256_text(row["source_code"]) != row["source_sha256"]:
            raise DatabaseError("Stored source failed its SHA-256 integrity check. Re-ingest the repository.")
        annotations = Perspectives(
            behavior=row.pop("behavior_text"), errors=row.pop("errors_text"),
            architecture=row.pop("architecture_text"),
        )
        evidence.append(CodeEvidence(
            **row, repository=name, citation=f"C{index}", annotations=annotations,
        ))
    return evidence
