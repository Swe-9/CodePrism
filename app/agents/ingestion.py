"""Parse -> three English perspectives -> three vectors -> atomic snapshot.

LLM work happens outside a database transaction. A session advisory lock prevents
concurrent ingestion of the same repository name. Only after every annotation
and embedding validates do we upsert code, prune removed functions and switch
the repository's active profile in ONE transaction. Failures keep the old index.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from app.db import Database
from app.insights import summary_for_ingestion
from app.llm import (
    BATCH_MAX_CHARS,
    BATCH_SIZE,
    OFFLINE_NOTICE,
    AnnotationProvider,
    ProviderError,
    validate_vectors,
)
from app.models import IngestionSummary, Perspectives
from app.orm import analysis_files
from app.parsing import ParseError, parse_repository
from app.settings import Settings


class IngestionError(RuntimeError):
    pass


class IngestionBusy(IngestionError):
    pass


UPSERT_UNIT = """
INSERT INTO assistant.code_units (
    repository_id, unit_key, file_path, qualname, language, start_line, end_line,
    source_code, source_sha256, context_text, context_sha256,
    behavior_text, errors_text, architecture_text,
    behavior_vector, errors_vector, architecture_vector,
    annotation_profile_id, last_changed_run_id, embedding_dimensions
) VALUES (
    %(repository_id)s, %(unit_key)s, %(file_path)s, %(qualname)s, %(language)s,
    %(start_line)s, %(end_line)s, %(source_code)s, %(source_sha256)s,
    %(context_text)s, %(context_sha256)s,
    %(behavior_text)s, %(errors_text)s, %(architecture_text)s,
    %(behavior_vector)s, %(errors_vector)s, %(architecture_vector)s,
    %(profile_id)s, %(run_id)s, %(embedding_dimensions)s
)
ON CONFLICT (repository_id, unit_key) DO UPDATE SET
    file_path = EXCLUDED.file_path, qualname = EXCLUDED.qualname,
    language = EXCLUDED.language, start_line = EXCLUDED.start_line, end_line = EXCLUDED.end_line,
    source_code = EXCLUDED.source_code, source_sha256 = EXCLUDED.source_sha256,
    context_text = EXCLUDED.context_text, context_sha256 = EXCLUDED.context_sha256,
    behavior_text = EXCLUDED.behavior_text, errors_text = EXCLUDED.errors_text,
    architecture_text = EXCLUDED.architecture_text,
    behavior_vector = EXCLUDED.behavior_vector, errors_vector = EXCLUDED.errors_vector,
    architecture_vector = EXCLUDED.architecture_vector,
    annotation_profile_id = EXCLUDED.annotation_profile_id,
    embedding_dimensions = EXCLUDED.embedding_dimensions,
    last_changed_run_id = EXCLUDED.last_changed_run_id, indexed_at = now()
"""


def repository_name(folder: str | Path, explicit: str | None) -> str:
    name = explicit if explicit is not None else re.sub(r"[^A-Za-z0-9_.-]+", "-", Path(folder).resolve().name).strip("-.")
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name):
        raise IngestionError("Repository name must be 1-80 letters/numbers/dashes/dots/underscores.")
    return name


def batches(units: list, size: int = BATCH_SIZE, max_chars: int = BATCH_MAX_CHARS) -> list[list]:
    """Consecutive groups of at most ``size`` units and ``max_chars`` of source+context each."""
    groups, current, chars = [], [], 0
    for unit in units:
        length = len(unit.source_code) + len(unit.context_text)
        if current and (len(current) >= size or chars + length > max_chars):
            groups.append(current)
            current, chars = [], 0
        current.append(unit)
        chars += length
    if current:
        groups.append(current)
    return groups


def annotate(provider: AnnotationProvider, units: list, workers: int, batched: bool) -> list[Perspectives]:
    """One validated annotation per unit, in order. Batched providers get groups of units per call."""
    groups = batches(units) if batched else [[unit] for unit in units]
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(groups) or 1))) as pool:
        results = list(pool.map(provider.generate_batch, groups))
    flat = [Perspectives.model_validate(item) for group in results for item in group]
    if len(flat) != len(units):
        raise ProviderError("The provider returned the wrong number of annotations; nothing was saved.")
    return flat


def ingest_repository(
    folder: str | Path,
    database: Database,
    provider: AnnotationProvider,
    *,
    name: str | None = None,
    force: bool = False,
    settings: Settings | None = None,
    owner_id=None,
) -> IngestionSummary:
    """Index ``folder`` as project ``name``. ``owner_id`` makes it private to that account; ``None`` makes it a
    shared project (local installs, the CLI and the seeded demo), visible to every account."""
    started = time.perf_counter()
    name = repository_name(folder, name)
    profile = provider.profile
    database.initialize()
    lock_key = f"assistant-ingest:{owner_id or 'shared'}:{name}"
    run_id = None
    with database.connect() as conn:
        locked = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked", (lock_key,)
        ).fetchone()["locked"]
        if not locked:
            raise IngestionBusy(f"Repository '{name}' is already being ingested. Retry when it finishes.")
        try:
            # Lock before reading files, not only before writing their annotations.
            # A slow parse must not later overwrite a more recent ingestion snapshot.
            parsed = parse_repository(folder, settings or database.settings)
            config = settings or database.settings
            functions = sum(1 for unit in parsed.units if " \u00a7 " not in unit.qualname)
            if config.public and functions > config.public_max_functions:
                raise IngestionError(
                    f"This upload has {functions} functions; the public site indexes up to "
                    f"{config.public_max_functions}. Upload a smaller folder, or run CodePrism "
                    "locally for large repositories."
                )
            database.register_profile(conn, profile)
            # Names are unique per owner (and among shared projects), so look up within this owner only.
            owner_match = "owner_id = %(owner)s" if owner_id else "owner_id IS NULL"
            repository = conn.execute(
                f"SELECT * FROM assistant.repositories WHERE name = %(name)s AND {owner_match}",
                {"name": name, "owner": owner_id},
            ).fetchone()
            if repository is None:
                repository = conn.execute("""
                    INSERT INTO assistant.repositories (name, root_path, owner_id)
                    VALUES (%(name)s, %(root)s, %(owner)s) RETURNING *
                """, {"name": name, "root": parsed.root_path, "owner": owner_id}).fetchone()
            if repository["root_path"] != parsed.root_path:
                raise IngestionError(f"Repository name '{name}' belongs to another folder. Choose --name.")
            repo_id = repository["id"]
            run_id = uuid4()
            conn.execute("""
                INSERT INTO assistant.ingestion_runs
                    (id, repository_id, profile_id, status, units_discovered)
                VALUES (%s, %s, %s, 'running', %s)
            """, (run_id, repo_id, profile.id, len(parsed.units)))
            existing = {row["unit_key"]: row for row in conn.execute("""
                SELECT unit_key, source_code, context_text, source_sha256, context_sha256,
                       start_line, end_line, annotation_profile_id
                FROM assistant.code_units WHERE repository_id = %s
            """, (repo_id,)).fetchall()}
            changed = []
            for unit in parsed.units:
                previous = existing.get(unit.unit_key)
                if force or previous is None or (
                    previous["source_sha256"] != unit.source_sha256
                    or previous["context_sha256"] != unit.context_sha256
                    or previous["source_code"] != unit.source_code
                    or previous["context_text"] != unit.context_text
                    or previous["annotation_profile_id"] != profile.id
                    or previous["start_line"] != unit.start_line
                    or previous["end_line"] != unit.end_line
                ):
                    changed.append(unit)

            # Validate ALL output before any code-unit INSERT/UPDATE/DELETE.
            # Annotate in parallel (order preserved); the provider enforces rate limits. Gemini annotates
            # BATCH_SIZE units per call, which keeps free-tier quota use and wall time small.
            workers = 1 if profile.provider == "offline" else (settings or database.settings).ingestion_concurrency
            annotations = annotate(provider, changed, workers, batched=profile.provider == "gemini")
            texts = [text for perspective in annotations for text in perspective.ordered_texts()]
            vectors = validate_vectors(provider.embed_texts(texts), len(texts), profile.dimensions) if texts else []
            created = sum(unit.unit_key not in existing for unit in changed)
            updated = len(changed) - created
            skipped = len(parsed.units) - len(changed)
            # Files analysis reads besides functions (ORM models, compose/requirements, the GitHub source
            # record). Stored with the snapshot so the map still works where the folder does not persist.
            stored_files = analysis_files(parsed.root_path)
            source_record = Path(parsed.root_path) / ".source.json"
            if source_record.is_file():
                stored_files[".source.json"] = source_record.read_text(encoding="utf-8", errors="replace")
            with conn.transaction():
                for index, (unit, perspectives) in enumerate(zip(changed, annotations, strict=True)):
                    parameters = unit.model_dump(exclude={"facts"})
                    parameters.update(
                        repository_id=repo_id, profile_id=profile.id, run_id=run_id,
                        embedding_dimensions=profile.dimensions,
                        behavior_text=perspectives.behavior, errors_text=perspectives.errors,
                        architecture_text=perspectives.architecture,
                        behavior_vector=vectors[3 * index], errors_vector=vectors[3 * index + 1],
                        architecture_vector=vectors[3 * index + 2],
                    )
                    conn.execute(UPSERT_UNIT, parameters)
                deleted = conn.execute("""
                    DELETE FROM assistant.code_units
                    WHERE repository_id = %s AND NOT (unit_key = ANY(%s))
                """, (repo_id, [unit.unit_key for unit in parsed.units])).rowcount
                conn.execute("DELETE FROM assistant.repository_files WHERE repository_id = %s", (repo_id,))
                for path_name, content in stored_files.items():
                    conn.execute(
                        "INSERT INTO assistant.repository_files (repository_id, path, content) VALUES (%s, %s, %s)",
                        (repo_id, path_name[:500], content[:300_000].replace("\x00", "")),
                    )
                conn.execute("""
                    UPDATE assistant.repositories SET active_profile_id = %s, last_ingested_at = now()
                    WHERE id = %s
                """, (profile.id, repo_id))
                summary = IngestionSummary(
                    repository_id=repo_id, repository_name=name, run_id=run_id,
                    profile_id=profile.id, provider=profile.provider,
                    dimensions=profile.dimensions,
                    annotation_model=profile.annotation_model, embedding_model=profile.embedding_model,
                    files_parsed=parsed.python_files, units_discovered=len(parsed.units),
                    created=created, updated=updated, skipped=skipped, deleted=deleted,
                    vectors_generated=len(vectors), elapsed_seconds=round(time.perf_counter() - started, 3),
                    unsupported_files=parsed.unsupported_files, files_without_functions=parsed.files_without_functions,
                    languages=parsed.languages, skipped_files=parsed.skipped_files[:50],
                    notice=OFFLINE_NOTICE if profile.provider == "offline" else (
                        f"{profile.provider.upper()} MODE: generated English perspectives and semantic embeddings. "
                        "Raw source was stored independently, without LLM rewriting."
                    ),
                )
                conn.execute("""
                    UPDATE assistant.ingestion_runs
                    SET status = 'succeeded', finished_at = now(), created = %s, updated = %s,
                        skipped = %s, deleted = %s, summary = %s WHERE id = %s
                """, (created, updated, skipped, deleted, Jsonb(summary.model_dump(mode="json")), run_id))
            # Outside the write transaction: a static summary card of the committed snapshot.
            summary.code_summary = summary_for_ingestion(database, name, owner_id)
            if summary.code_summary:
                summary.source = summary.code_summary.get("source")
            return summary
        except Exception as exc:
            safe_message = str(exc) if isinstance(exc, (ProviderError, IngestionError)) else (
                f"Ingestion failed ({type(exc).__name__}); the previous code snapshot is preserved."
            )
            if run_id is not None:
                try:
                    conn.execute("""
                        UPDATE assistant.ingestion_runs
                        SET status = 'failed', finished_at = now(), error_message = %s WHERE id = %s
                    """, (safe_message[:2000], run_id))
                except psycopg.Error:
                    pass  # Connection loss must not hide the original failure.
            if isinstance(exc, (ProviderError, IngestionError, ParseError)):
                raise
            raise IngestionError(safe_message) from exc
        finally:
            if not conn.closed:
                conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock_key,))
