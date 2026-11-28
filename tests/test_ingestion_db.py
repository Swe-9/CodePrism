import numpy as np
import psycopg
import pytest

from app.agents.ingestion import IngestionBusy, IngestionError, ingest_repository
from app.db import VECTOR_COLUMNS, vector_array
from app.llm import OfflineProvider, ProviderError
from app.models import AnnotationProfile
from app.parsing import ParseError
from app.settings import PROJECT_ROOT
from app.verification import snapshot_fingerprint, verify_repository

pytestmark = pytest.mark.integration


def two_functions(folder):
    (folder / "service.py").write_text('def one():\n    return {"ok": True}\n\ndef two():\n    return 2\n')


def test_sample_perspectives_and_vectors_are_really_in_postgresql(database, repo_name):
    folder = PROJECT_ROOT / "sample_repo"
    first = ingest_repository(folder, database, OfflineProvider(), name=repo_name)
    assert (first.created, first.updated, first.vectors_generated) == (132, 0, 396)
    report = verify_repository(database, folder, repo_name)
    assert report["all_checks_passed"]
    assert (report["python_files"], report["code_units"], report["stored_vectors"]) == (29, 132, 396)
    assert report["server"]["pgvector_version"].startswith("0.8.")
    assert not report["server"]["app_is_superuser"]
    assert all(annotation["dimensions"] == 1536 for unit in report["units"]
               for annotation in unit["annotations"].values())
    # The static code summary card is generated automatically after every ingestion.
    assert first.code_summary and first.code_summary["counts"]["functions"] + first.code_summary["counts"]["sections"] == 132
    assert first.code_summary["source"] == {"kind": "local", "label": "sample_repo"}


def test_second_ingestion_is_a_true_noop_for_code_and_vectors(database, repo_name, tmp_path):
    two_functions(tmp_path)
    provider = OfflineProvider()
    first = ingest_repository(tmp_path, database, provider, name=repo_name)
    before = snapshot_fingerprint(database, repo_name)
    second = ingest_repository(tmp_path, database, provider, name=repo_name)
    assert first.created == 2
    assert (second.created, second.updated, second.deleted, second.vectors_generated) == (0, 0, 0, 0)
    assert second.skipped == 2
    assert snapshot_fingerprint(database, repo_name) == before
    with database.connect() as conn:
        statuses = conn.execute(
            "SELECT status FROM assistant.ingestion_runs WHERE repository_id = %s", (first.repository_id,)
        ).fetchall()
    assert len(statuses) == 2 and all(row["status"] == "succeeded" for row in statuses)


def test_changes_additions_and_deletions_update_snapshot_without_duplicate_ids(database, repo_name, tmp_path):
    two_functions(tmp_path)
    provider = OfflineProvider()
    ingest_repository(tmp_path, database, provider, name=repo_name)
    original_id = database.list_units(repo_name)[0]["id"]
    (tmp_path / "service.py").write_text('def one():\n    return {"ok": False}\n\ndef three():\n    return 3\n')
    update = ingest_repository(tmp_path, database, provider, name=repo_name)
    assert (update.created, update.updated, update.deleted, update.skipped) == (1, 1, 1, 0)
    units = database.list_units(repo_name)
    assert [unit["qualname"] for unit in units] == ["one", "three"]
    assert units[0]["id"] == original_id
    assert verify_repository(database, tmp_path, repo_name)["all_checks_passed"]


def test_dependency_context_change_triggers_reannotation(database, repo_name, tmp_path):
    path = tmp_path / "service.py"
    path.write_text('URL = "old"\ndef call(): return client.get(URL)\n')
    provider = OfflineProvider()
    ingest_repository(tmp_path, database, provider, name=repo_name)
    path.write_text('URL = "new"\ndef call(): return client.get(URL)\n')
    update = ingest_repository(tmp_path, database, provider, name=repo_name)
    assert update.updated == 1 and update.vectors_generated == 3


def test_provider_failure_preserves_previous_snapshot_and_records_failed_run(database, repo_name, tmp_path):
    two_functions(tmp_path)
    good = OfflineProvider()
    ingest_repository(tmp_path, database, good, name=repo_name)
    before = snapshot_fingerprint(database, repo_name)

    class FailingProvider(OfflineProvider):
        calls = 0

        def generate_perspectives(self, unit):
            self.calls += 1
            if self.calls == 2:
                raise ProviderError("Deliberate generation failure for rollback test")
            return super().generate_perspectives(unit)

    with pytest.raises(ProviderError):
        ingest_repository(tmp_path, database, FailingProvider(), name=repo_name, force=True)
    assert snapshot_fingerprint(database, repo_name) == before
    with database.connect() as conn:
        run = conn.execute("""
            SELECT status, error_message FROM assistant.ingestion_runs
            WHERE repository_id = (SELECT id FROM assistant.repositories WHERE name = %s)
            ORDER BY started_at DESC LIMIT 1
        """, (repo_name,)).fetchone()
    assert run["status"] == "failed"
    assert "Deliberate generation failure" in run["error_message"]
    # Lock was released even on failure.
    assert ingest_repository(tmp_path, database, good, name=repo_name).skipped == 2


def test_invalid_embeddings_cannot_partially_replace_good_data(database, repo_name, tmp_path):
    two_functions(tmp_path)
    ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    before = snapshot_fingerprint(database, repo_name)

    class BadVectors(OfflineProvider):
        def embed_texts(self, texts):
            return [np.zeros(1536) for _ in texts]

    with pytest.raises(ProviderError, match="finite and nonzero"):
        ingest_repository(tmp_path, database, BadVectors(), name=repo_name, force=True)
    assert snapshot_fingerprint(database, repo_name) == before


def test_profile_change_replaces_all_annotations_atomically(database, repo_name, tmp_path):
    two_functions(tmp_path)
    old = ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)

    class SimulatedOpenAI(OfflineProvider):
        # Test double only. No real API/network is used by any integration test.
        profile = AnnotationProfile(
            provider="openai", annotation_model="test-double", embedding_model="test-double"
        )

    changed = ingest_repository(tmp_path, database, SimulatedOpenAI(), name=repo_name)
    assert changed.profile_id != old.profile_id
    assert (changed.created, changed.updated, changed.skipped, changed.vectors_generated) == (0, 2, 0, 6)
    with database.connect() as conn:
        row = conn.execute("""
            SELECT count(DISTINCT annotation_profile_id) AS profiles,
                   min(annotation_profile_id) AS profile
            FROM assistant.code_units WHERE repository_id = %s
        """, (changed.repository_id,)).fetchone()
    assert row["profiles"] == 1 and row["profile"] == changed.profile_id
    assert next(row for row in database.stats()["repositories"] if row["name"] == repo_name)["active_profile_id"] == changed.profile_id


def test_parse_failure_and_empty_repository_never_prune_good_snapshot(database, repo_name, tmp_path):
    two_functions(tmp_path)
    ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    before = snapshot_fingerprint(database, repo_name)
    (tmp_path / "bad.py").write_text("def bad(:\n")
    with pytest.raises(ParseError):
        ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    assert snapshot_fingerprint(database, repo_name) == before
    for path in tmp_path.glob("*.py"):
        path.unlink()
    with pytest.raises(ParseError, match="No indexable code"):
        ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    assert snapshot_fingerprint(database, repo_name) == before


def test_same_repository_name_cannot_overwrite_another_folder(database, repo_name, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    two_functions(a)
    two_functions(b)
    ingest_repository(a, database, OfflineProvider(), name=repo_name)
    before = snapshot_fingerprint(database, repo_name)
    with pytest.raises(IngestionError, match="another folder"):
        ingest_repository(b, database, OfflineProvider(), name=repo_name)
    assert snapshot_fingerprint(database, repo_name) == before


def test_concurrent_ingestion_of_same_name_is_rejected(database, repo_name, tmp_path, monkeypatch):
    two_functions(tmp_path)
    def must_not_parse(*args, **kwargs):
        pytest.fail("A concurrent ingestion must be rejected before reading files")

    monkeypatch.setattr("app.agents.ingestion.parse_repository", must_not_parse)
    lock = f"assistant-ingest:shared:{repo_name}"  # shared project (no owner); private ones use the owner id
    with database.connect() as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (lock,))
        try:
            with pytest.raises(IngestionBusy):
                ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock,))


def test_database_itself_enforces_annotation_completeness(database, repo_name, tmp_path):
    two_functions(tmp_path)
    summary = ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    with database.connect() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE assistant.code_units SET errors_text = ' ' WHERE repository_id = %s", (summary.repository_id,))
        with pytest.raises(psycopg.errors.NotNullViolation):
            conn.execute("UPDATE assistant.code_units SET architecture_vector = NULL WHERE repository_id = %s", (summary.repository_id,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE assistant.code_units SET behavior_vector = %s WHERE repository_id = %s", (np.zeros(1536), summary.repository_id))
    assert verify_repository(database, tmp_path, repo_name)["all_checks_passed"]


def test_pgvector_similarity_query_returns_exact_raw_function(database, repo_name, tmp_path):
    two_functions(tmp_path)
    summary = ingest_repository(tmp_path, database, OfflineProvider(), name=repo_name)
    with database.connect() as conn:
        expected = conn.execute("""
            SELECT * FROM assistant.code_units WHERE repository_id = %s AND qualname = 'one'
        """, (summary.repository_id,)).fetchone()
        query_vector = vector_array(expected["errors_vector"])
        hit = conn.execute("""
            SELECT qualname, source_code, 1 - (errors_vector <=> %s) AS similarity
            FROM assistant.code_units
            WHERE repository_id = %s AND annotation_profile_id = %s
            ORDER BY errors_vector <=> %s LIMIT 1
        """, (query_vector, summary.repository_id, summary.profile_id, query_vector)).fetchone()
    assert hit["qualname"] == "one"
    assert hit["source_code"] == expected["source_code"]
    assert hit["similarity"] == pytest.approx(1, abs=1e-5)
    assert set(VECTOR_COLUMNS.values()) == {"behavior_vector", "errors_vector", "architecture_vector"}


def test_external_provider_annotates_in_parallel_and_keeps_function_order(database, repo_name, tmp_path):
    import threading
    import time

    for index in range(6):
        (tmp_path / f"m{index}.py").write_text(f"def f{index}(x):\n    return x + {index}\n", encoding="utf-8")
    lock, active, peak = threading.Lock(), [0], [0]

    class SlowParallelDouble(OfflineProvider):
        # Test double only; simulates a slow external model without network calls.
        profile = AnnotationProfile(
            provider="openai", annotation_model="parallel-double", embedding_model="test-double",
        )

        def generate_perspectives(self, unit):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.15)
            with lock:
                active[0] -= 1
            return super().generate_perspectives(unit)

    started = time.perf_counter()
    summary = ingest_repository(tmp_path, database, SlowParallelDouble(), name=repo_name)
    elapsed = time.perf_counter() - started
    assert summary.created == 6 and summary.vectors_generated == 18
    assert peak[0] > 1 and elapsed < 6 * 0.15
    with database.connect() as conn:
        rows = conn.execute("""
            SELECT qualname, behavior_text FROM assistant.code_units WHERE repository_id = %s
        """, (summary.repository_id,)).fetchall()
    # Each stored annotation belongs to its own function despite parallel generation.
    assert {row["qualname"] for row in rows} == {f"f{i}" for i in range(6)}
    assert all(row["qualname"] in row["behavior_text"] for row in rows)
