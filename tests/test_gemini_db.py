from uuid import uuid4

import numpy as np
import psycopg
import pytest
from psycopg import sql

from app.agents.ingestion import ingest_repository
from app.db import SCHEMA_V1, SCHEMA_V2, VECTOR_COLUMNS, vector_array
from app.llm import OfflineProvider, ProviderError
from app.models import AnnotationProfile, Perspective
from app.retrieval import ProfileMismatch, search_code
from app.verification import snapshot_fingerprint, verify_repository

pytestmark = pytest.mark.integration


class GeminiTestDouble(OfflineProvider):
    # Explicit test double, no live Gemini calls in this suite.
    profile = AnnotationProfile(provider="gemini", annotation_model="test-flash", embedding_model="test-embedding", dimensions=768)

    def embed_texts(self, texts):
        result = [vector[:768] for vector in super().embed_texts(texts)]
        return [vector / np.linalg.norm(vector) for vector in result]


def test_switch_to_768_preserves_source_and_failure_preserves_old_vectors(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text('def charge():\n    """Charge a payment."""\n    raise ValueError("declined")\n')
    ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    old = snapshot_fingerprint(database, repo_name)
    old_unit = database.get_unit(database.list_units(repo_name)[0]["id"])

    class Failure(GeminiTestDouble):
        def embed_texts(self, texts):
            raise ProviderError("test quota exceeded")

    with pytest.raises(ProviderError):
        ingest_repository(tmp_path, database, Failure(), name=repo_name)
    assert snapshot_fingerprint(database, repo_name) == old
    provider = GeminiTestDouble()
    summary = ingest_repository(tmp_path, database, provider, name=repo_name)
    assert summary.dimensions == 768 and summary.updated == 1 and summary.vectors_generated == 3
    new_unit = database.get_unit(old_unit["id"], include_vectors=True)
    assert new_unit["source_code"] == old_unit["source_code"]
    assert new_unit["source_sha256"] == old_unit["source_sha256"]
    assert new_unit["embedding_dimensions"] == 768
    assert all(len(a["vector"]) == 768 for a in new_unit["annotations"].values())
    assert verify_repository(database, tmp_path, repo_name)["all_checks_passed"]
    for lens in Perspective:
        vector = np.array(new_unit["annotations"][lens.value]["vector"], dtype=np.float32)
        hits = search_code(database, repo_name, provider.profile, lens, vector, 1)
        assert len(hits) == 1 and hits[0].similarity == pytest.approx(1, abs=1e-5)
        assert hits[0].embedding_dimensions == 768
    with pytest.raises(ProfileMismatch):
        search_code(database, repo_name, OfflineProvider().profile, Perspective.ERRORS, np.ones(1536), 1)
    repeat = ingest_repository(tmp_path, database, provider, name=repo_name)
    assert repeat.skipped == 1 and repeat.vectors_generated == 0
    with database.connect() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE assistant.code_units SET errors_vector = %s WHERE id = %s", (np.ones(1536), old_unit["id"]))
        # Correctly-shaped vectors must also match the referenced profile's size.
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute("UPDATE assistant.code_units SET embedding_dimensions = 1536, behavior_vector = %s, errors_vector = %s, architecture_vector = %s WHERE id = %s", (np.ones(1536), np.ones(1536), np.ones(1536), old_unit["id"]))
        conn.execute("SET enable_seqscan = off")
        plan = conn.execute("EXPLAIN SELECT id FROM assistant.code_units WHERE embedding_dimensions = 768 ORDER BY errors_vector::vector(768) <=> %s LIMIT 1", (np.ones(768),)).fetchall()
        assert "code_units_errors_768_hnsw" in str(plan)


def test_v1_migration_preserves_every_existing_vector_and_source(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text("def original(): return 42\n")
    result = ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    schema = "migration_test_" + uuid4().hex
    with database.connect() as conn:
        try:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            conn.execute(SCHEMA_V1.replace("assistant.", schema + "."))
            for table in ("annotation_profiles", "repositories", "ingestion_runs"):
                # Copy only the columns the v1 table has (later versions added e.g. repositories.owner_id).
                v1_columns = [row["column_name"] for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
                    "ORDER BY ordinal_position", (schema, table)).fetchall()]
                column_list = sql.SQL(", ").join(sql.Identifier(name) for name in v1_columns)
                conn.execute(sql.SQL("INSERT INTO {}.{} ({}) SELECT {} FROM assistant.{} WHERE {} = %s").format(
                    sql.Identifier(schema), sql.Identifier(table), column_list, column_list, sql.Identifier(table),
                    sql.Identifier("id" if table in {"annotation_profiles", "repositories"} else "repository_id"),
                ), (result.profile_id if table == "annotation_profiles" else result.repository_id,))
            columns = [row["column_name"] for row in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = 'code_units' ORDER BY ordinal_position", (schema,)).fetchall()]
            names = sql.SQL(", ").join(map(sql.Identifier, columns))
            conn.execute(sql.SQL("INSERT INTO {}.code_units ({}) SELECT {} FROM assistant.code_units WHERE repository_id = %s").format(sql.Identifier(schema), names, names), (result.repository_id,))
            before = conn.execute(sql.SQL("SELECT * FROM {}.code_units").format(sql.Identifier(schema))).fetchone()
            conn.execute(SCHEMA_V2.replace("assistant.", schema + "."))
            after = conn.execute(sql.SQL("SELECT * FROM {}.code_units").format(sql.Identifier(schema))).fetchone()
            assert after["id"] == before["id"] and after["source_code"] == before["source_code"]
            assert after["embedding_dimensions"] == 1536
            for column in VECTOR_COLUMNS.values():
                assert np.array_equal(vector_array(before[column]), vector_array(after[column]))
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
