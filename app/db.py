"""Versioned PostgreSQL schema: one exact-code record, three vector annotations.

Each perspective has its own text column, vector column and HNSW index.
Raw code is never reconstructed from an LLM response. Provider/model/prompt
provenance is mandatory; a search must filter by annotation_profile_id.
"""

from contextlib import contextmanager
from typing import Any
from uuid import UUID

import numpy as np
import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row

from app.models import AnnotationProfile, Perspective, sha256_text
from app.settings import Settings

# Identifier routing must use this allowlist, never user/LLM-supplied SQL.
VECTOR_COLUMNS = {
    Perspective.BEHAVIOR: "behavior_vector",
    Perspective.ERRORS: "errors_vector",
    Perspective.ARCHITECTURE: "architecture_vector",
}

# Project visibility, applied to EVERY repository lookup. A project is visible to a viewer when it is shared
# (owner_id IS NULL: the demo and projects that predate accounts) or owned by that viewer. Where the same name
# exists twice (a shared project and a private copy), the viewer's own copy wins.
#   viewer = None  -> no account filter (local single-user installs, CLI, tests)
#   viewer = UUID  -> shared projects + that account's own projects
VISIBLE = "(%(viewer)s::uuid IS NULL OR r.owner_id IS NULL OR r.owner_id = %(viewer)s::uuid)"
PREFER_OWN = "ORDER BY (r.owner_id IS NULL) ASC LIMIT 1"

SCHEMA_VERSION = 4
SCHEMA_V1 = """
CREATE TABLE assistant.annotation_profiles (
    id                  text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{64}$'),
    provider            text NOT NULL CHECK (provider IN ('offline', 'openai')),
    annotation_model    text NOT NULL,
    embedding_model     text NOT NULL,
    dimensions          integer NOT NULL CHECK (dimensions = 1536),
    prompt_version      text NOT NULL,
    parser_version      text NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE assistant.repositories (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name                text NOT NULL UNIQUE,
    root_path           text NOT NULL,
    active_profile_id   text REFERENCES assistant.annotation_profiles(id),
    created_at          timestamptz NOT NULL DEFAULT now(),
    last_ingested_at     timestamptz
);

CREATE TABLE assistant.ingestion_runs (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    repository_id       uuid NOT NULL REFERENCES assistant.repositories(id) ON DELETE CASCADE,
    profile_id          text NOT NULL REFERENCES assistant.annotation_profiles(id),
    status              text NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    started_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz,
    units_discovered    integer NOT NULL DEFAULT 0,
    created             integer NOT NULL DEFAULT 0,
    updated             integer NOT NULL DEFAULT 0,
    skipped             integer NOT NULL DEFAULT 0,
    deleted             integer NOT NULL DEFAULT 0,
    summary             jsonb,
    error_message       text
);

CREATE TABLE assistant.code_units (
    id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    repository_id          uuid NOT NULL REFERENCES assistant.repositories(id) ON DELETE CASCADE,
    unit_key               text NOT NULL,
    file_path              text NOT NULL,
    qualname               text NOT NULL,
    language               text NOT NULL CHECK (language = 'python'),
    start_line             integer NOT NULL CHECK (start_line > 0),
    end_line               integer NOT NULL CHECK (end_line >= start_line),
    source_code            text NOT NULL CHECK (length(source_code) > 0),
    source_sha256          text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    context_text           text NOT NULL,
    context_sha256         text NOT NULL CHECK (context_sha256 ~ '^[0-9a-f]{64}$'),
    behavior_text          text NOT NULL CHECK (length(btrim(behavior_text)) > 0),
    errors_text            text NOT NULL CHECK (length(btrim(errors_text)) > 0),
    architecture_text      text NOT NULL CHECK (length(btrim(architecture_text)) > 0),
    behavior_vector        vector(1536) NOT NULL CHECK (vector_norm(behavior_vector) > 0),
    errors_vector          vector(1536) NOT NULL CHECK (vector_norm(errors_vector) > 0),
    architecture_vector    vector(1536) NOT NULL CHECK (vector_norm(architecture_vector) > 0),
    annotation_profile_id  text NOT NULL REFERENCES assistant.annotation_profiles(id),
    last_changed_run_id    uuid NOT NULL REFERENCES assistant.ingestion_runs(id),
    indexed_at             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repository_id, unit_key)
);

CREATE INDEX code_units_repository_idx ON assistant.code_units (repository_id);
CREATE INDEX code_units_profile_idx ON assistant.code_units (annotation_profile_id);
CREATE INDEX code_units_behavior_hnsw ON assistant.code_units USING hnsw (behavior_vector vector_cosine_ops);
CREATE INDEX code_units_errors_hnsw ON assistant.code_units USING hnsw (errors_vector vector_cosine_ops);
CREATE INDEX code_units_architecture_hnsw ON assistant.code_units USING hnsw (architecture_vector vector_cosine_ops);
"""

SCHEMA_V2 = """
ALTER TABLE assistant.annotation_profiles DROP CONSTRAINT annotation_profiles_provider_check;
ALTER TABLE assistant.annotation_profiles ADD CHECK (provider IN ('offline', 'openai', 'gemini'));
ALTER TABLE assistant.annotation_profiles DROP CONSTRAINT annotation_profiles_dimensions_check;
ALTER TABLE assistant.annotation_profiles ADD CHECK (dimensions IN (768, 1536));
ALTER TABLE assistant.annotation_profiles ADD UNIQUE (id, dimensions);

DROP INDEX assistant.code_units_behavior_hnsw;
DROP INDEX assistant.code_units_errors_hnsw;
DROP INDEX assistant.code_units_architecture_hnsw;
ALTER TABLE assistant.code_units
    ADD COLUMN embedding_dimensions integer NOT NULL DEFAULT 1536,
    ALTER COLUMN behavior_vector TYPE vector,
    ALTER COLUMN errors_vector TYPE vector,
    ALTER COLUMN architecture_vector TYPE vector;
ALTER TABLE assistant.code_units ALTER COLUMN embedding_dimensions DROP DEFAULT;
ALTER TABLE assistant.code_units ADD CONSTRAINT code_units_vector_dimensions_match CHECK (
    embedding_dimensions IN (768, 1536)
    AND vector_dims(behavior_vector) = embedding_dimensions
    AND vector_dims(errors_vector) = embedding_dimensions
    AND vector_dims(architecture_vector) = embedding_dimensions
);
ALTER TABLE assistant.code_units ADD CONSTRAINT code_units_profile_dimensions_fk
    FOREIGN KEY (annotation_profile_id, embedding_dimensions)
    REFERENCES assistant.annotation_profiles (id, dimensions);
"""
# The dimension-specific expression/partial indexes preserve existing vectors;
# no padding, truncation, table deletion or relabeling another provider's index.
for _dimension in (768, 1536):
    for _lens, _column in VECTOR_COLUMNS.items():
        _suffix = "" if _dimension == 1536 else "_768"
        SCHEMA_V2 += f"""
CREATE INDEX code_units_{_lens.value}{_suffix}_hnsw ON assistant.code_units
    USING hnsw (({_column}::vector({_dimension})) vector_cosine_ops)
    WHERE embedding_dimensions = {_dimension};
"""

# v3: index JavaScript/TypeScript/Go/Java/Rust/... functions and doc/config chunks too.
SCHEMA_V3 = """
ALTER TABLE assistant.code_units DROP CONSTRAINT IF EXISTS code_units_language_check;
ALTER TABLE assistant.code_units ADD CONSTRAINT code_units_language_check
    CHECK (language ~ '^[a-z][a-z0-9_+#-]{0,31}$');
CREATE INDEX code_units_language_idx ON assistant.code_units (repository_id, language);
"""

# v4: serverless deployments keep no snapshot on disk between requests.
#  - repository_files: the few non-function files analysis reads (ORM models, compose/requirements,
#    the GitHub source record), stored with the repository instead of only on disk.
#  - rate_limits: fixed-window request counters shared across serverless instances.
SCHEMA_V4 = """
CREATE TABLE assistant.repository_files (
    repository_id  uuid NOT NULL REFERENCES assistant.repositories(id) ON DELETE CASCADE,
    path           text NOT NULL CHECK (length(path) BETWEEN 1 AND 500),
    content        text NOT NULL CHECK (length(content) <= 300000),
    PRIMARY KEY (repository_id, path)
);
CREATE TABLE assistant.rate_limits (
    bucket        text NOT NULL,
    window_start  timestamptz NOT NULL,
    hits          integer NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket, window_start)
);
CREATE INDEX rate_limits_window_idx ON assistant.rate_limits (window_start);
"""

# v5: accounts and per-account project privacy.
#  - users / sessions: email+password and demo accounts; sessions are opaque random tokens stored hashed.
#  - repositories.owner_id: NULL = shared with every signed-in account (the demo and the projects that
#    existed before accounts); otherwise visible only to its owner. Project names are unique per owner,
#    so two people can import the same GitHub repository without seeing each other's copy.
SCHEMA_V5 = """
CREATE TABLE assistant.users (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email          text NOT NULL CHECK (email = lower(email) AND length(email) BETWEEN 3 AND 254),
    display_name   text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 80),
    password_hash  text,
    google_sub     text UNIQUE,
    is_demo        boolean NOT NULL DEFAULT false,
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_login_at  timestamptz
);
CREATE UNIQUE INDEX users_email_key ON assistant.users (email);
CREATE TABLE assistant.sessions (
    token_hash  text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id     uuid NOT NULL REFERENCES assistant.users(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX sessions_user_idx ON assistant.sessions (user_id);
CREATE INDEX sessions_expiry_idx ON assistant.sessions (expires_at);
ALTER TABLE assistant.repositories ADD COLUMN owner_id uuid REFERENCES assistant.users(id) ON DELETE CASCADE;
ALTER TABLE assistant.repositories DROP CONSTRAINT repositories_name_key;
CREATE UNIQUE INDEX repositories_shared_name_key ON assistant.repositories (name) WHERE owner_id IS NULL;
CREATE UNIQUE INDEX repositories_owner_name_key ON assistant.repositories (owner_id, name) WHERE owner_id IS NOT NULL;
CREATE INDEX repositories_owner_idx ON assistant.repositories (owner_id);
"""

SCHEMA_V6 = """
-- Password reset links (single use, short-lived; only a SHA-256 of the emailed token is stored).
CREATE TABLE assistant.password_resets (
    token_hash  text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id     uuid NOT NULL REFERENCES assistant.users(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL,
    used_at     timestamptz
);
CREATE INDEX password_resets_user_idx ON assistant.password_resets (user_id);
-- Google sign-in: the state/nonce of an in-flight redirect (CSRF and replay protection), kept for 10 minutes.
CREATE TABLE assistant.oauth_states (
    state_hash  text PRIMARY KEY CHECK (state_hash ~ '^[0-9a-f]{64}$'),
    nonce       text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE assistant.users ADD COLUMN email_verified boolean NOT NULL DEFAULT false;
"""

MIGRATIONS = {1: SCHEMA_V1, 2: SCHEMA_V2, 3: SCHEMA_V3, 4: SCHEMA_V4, 5: SCHEMA_V5, 6: SCHEMA_V6}


def vector_array(value: Vector | np.ndarray) -> np.ndarray:
    """Normalize pgvector 0.5's Vector objects (older clients returned ndarrays)."""
    return value.to_numpy() if isinstance(value, Vector) else np.asarray(value, dtype=np.float32)


class DatabaseError(RuntimeError):
    pass


class Database:
    def __init__(self, settings: Settings):
        self.settings = settings

    def _raw_connection(self) -> psycopg.Connection:
        try:
            return psycopg.connect(
                self.settings.database_dsn(), autocommit=True, row_factory=dict_row,
                application_name="codeprism", connect_timeout=5,
            )
        except psycopg.Error as exc:
            raise DatabaseError(
                "Cannot connect to PostgreSQL. Run ./run.sh start-db or check DATABASE_URL."
            ) from exc

    @contextmanager
    def connect(self):
        with self._raw_connection() as conn:
            register_vector(conn)
            # pgvector 0.8 can continue scanning when repo/profile filters remove candidates.
            conn.execute("SET hnsw.iterative_scan = strict_order")
            yield conn

    def initialize(self) -> dict[str, Any]:
        with self._raw_connection() as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('assistant-schema', 0))")
                try:
                    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                except psycopg.errors.InsufficientPrivilege as exc:
                    raise DatabaseError(
                        "Ask the database admin to run CREATE EXTENSION vector; the app is not a superuser."
                    ) from exc
                version = conn.execute(
                    "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
                ).fetchone()["extversion"]
                if tuple(int(part) for part in version.split(".")[:2]) < (0, 8):
                    raise DatabaseError("pgvector >= 0.8 is required; upgrade the vector extension.")
                conn.execute("CREATE SCHEMA IF NOT EXISTS assistant")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS assistant.schema_migrations (
                        version integer PRIMARY KEY, installed_at timestamptz NOT NULL DEFAULT now()
                    )
                """)
                versions = {row["version"] for row in conn.execute(
                    "SELECT version FROM assistant.schema_migrations"
                ).fetchall()}
                if versions - set(MIGRATIONS):
                    raise DatabaseError("Database schema is newer than this app. Upgrade the app first.")
                for migration, statements in MIGRATIONS.items():
                    if migration not in versions:
                        conn.execute(statements)
                        conn.execute(
                            "INSERT INTO assistant.schema_migrations (version) VALUES (%s)",
                            (migration,),
                        )
            return self.server_info(conn)

    @staticmethod
    def server_info(conn: psycopg.Connection) -> dict[str, Any]:
        info = conn.execute("""
            SELECT current_setting('server_version') AS postgresql_version,
                   (SELECT extversion FROM pg_extension WHERE extname = 'vector') AS pgvector_version,
                   current_database() AS database, current_user AS database_user,
                   (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS app_is_superuser,
                   (SELECT max(version) FROM assistant.schema_migrations) AS schema_version
        """).fetchone()
        return dict(info)

    @staticmethod
    def register_profile(conn: psycopg.Connection, profile: AnnotationProfile) -> None:
        conn.execute("""
            INSERT INTO assistant.annotation_profiles
                (id, provider, annotation_model, embedding_model, dimensions, prompt_version, parser_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING
        """, (
            profile.id, profile.provider, profile.annotation_model, profile.embedding_model,
            profile.dimensions, profile.prompt_version, profile.parser_version,
        ))

    def stats(self, viewer: UUID | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            return {
                **self.server_info(conn),
                "repositories": conn.execute(f"""
                    SELECT DISTINCT ON (r.name) r.id, r.name, r.root_path, r.last_ingested_at, r.active_profile_id,
                           (r.owner_id IS NULL) AS shared,
                           p.provider, p.annotation_model, p.embedding_model, p.dimensions,
                           count(c.id)::integer AS code_units,
                           (3 * count(c.id))::integer AS annotation_vectors
                    FROM assistant.repositories r
                    LEFT JOIN assistant.annotation_profiles p ON p.id = r.active_profile_id
                    LEFT JOIN assistant.code_units c ON c.repository_id = r.id
                    WHERE {VISIBLE}
                    GROUP BY r.id, p.id ORDER BY r.name, (r.owner_id IS NULL) ASC
                """, {"viewer": viewer}).fetchall(),
            }

    def resolve_repository_id(self, conn, name: str, viewer: UUID | None) -> UUID | None:
        """The id of the project ``name`` that ``viewer`` may see (their own copy first), else None."""
        row = conn.execute(
            f"SELECT r.id FROM assistant.repositories r WHERE r.name = %(name)s AND {VISIBLE} {PREFER_OWN}",
            {"name": name, "viewer": viewer},
        ).fetchone()
        return row["id"] if row else None

    def list_units(self, repo: str | None = None, limit: int = 50, offset: int = 0,
                   viewer: UUID | None = None) -> list[dict]:
        with self.connect() as conn:
            repo_id = self.resolve_repository_id(conn, repo, viewer) if repo else None
            if repo and repo_id is None:
                return []
            return conn.execute(f"""
                SELECT c.id, r.name AS repository, c.file_path, c.qualname, c.language, c.start_line, c.end_line,
                       c.source_sha256, c.annotation_profile_id, p.provider, c.indexed_at
                FROM assistant.code_units c
                JOIN assistant.repositories r ON r.id = c.repository_id
                JOIN assistant.annotation_profiles p ON p.id = c.annotation_profile_id
                WHERE (%(repo_id)s::uuid IS NULL OR r.id = %(repo_id)s::uuid) AND {VISIBLE}
                ORDER BY r.name, c.file_path, c.start_line LIMIT %(limit)s OFFSET %(offset)s
            """, {"repo_id": repo_id, "viewer": viewer, "limit": limit, "offset": offset}).fetchall()

    def find_units(self, repo: str, file_path: str, qualname: str, viewer: UUID | None = None) -> list[dict]:
        """Stable, human-readable lookup for share links (UUIDs differ between installs)."""
        with self.connect() as conn:
            repo_id = self.resolve_repository_id(conn, repo, viewer)
            if repo_id is None:
                return []
            return conn.execute("""
                SELECT c.id, r.name AS repository, c.file_path, c.qualname, c.start_line, c.end_line
                FROM assistant.code_units c JOIN assistant.repositories r ON r.id = c.repository_id
                WHERE r.id = %(repo_id)s AND c.qualname = %(qualname)s AND (%(file)s = '' OR c.file_path = %(file)s)
                ORDER BY c.file_path, c.start_line LIMIT 20
            """, {"repo_id": repo_id, "qualname": qualname, "file": file_path}).fetchall()

    def repository_snapshot(self, name: str, viewer: UUID | None = None) -> tuple[dict | None, list[dict]]:
        """Repository row plus every unit's exact source, context and two annotations (no vectors)."""
        with self.connect() as conn:
            repository = conn.execute(f"""
                SELECT r.id, r.name, r.root_path, r.active_profile_id, r.last_ingested_at, r.owner_id,
                       p.provider, p.annotation_model
                FROM assistant.repositories r
                LEFT JOIN assistant.annotation_profiles p ON p.id = r.active_profile_id
                WHERE r.name = %(name)s AND {VISIBLE} {PREFER_OWN}
            """, {"name": name, "viewer": viewer}).fetchone()
            if repository is None:
                return None, []
            units = conn.execute("""
                SELECT id, file_path, qualname, language, start_line, end_line, source_code, source_sha256,
                       context_text, context_sha256, architecture_text, errors_text, behavior_text
                FROM assistant.code_units WHERE repository_id = %s ORDER BY file_path, start_line
            """, (repository["id"],)).fetchall()
            # Non-function files analysis needs (ORM models, config, GitHub source record).
            repository["files"] = {row["path"]: row["content"] for row in conn.execute(
                "SELECT path, content FROM assistant.repository_files WHERE repository_id = %s ORDER BY path",
                (repository["id"],),
            ).fetchall()}
        for unit in units:
            if sha256_text(unit["source_code"]) != unit["source_sha256"]:
                raise DatabaseError("Stored source failed its SHA-256 integrity check. Re-ingest the repository.")
        return repository, units

    def get_unit(self, unit_id: UUID, include_vectors: bool = False, viewer: UUID | None = None) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(f"""
                SELECT c.*, r.name AS repository, p.provider, p.annotation_model, p.embedding_model
                FROM assistant.code_units c
                JOIN assistant.repositories r ON r.id = c.repository_id
                JOIN assistant.annotation_profiles p ON p.id = c.annotation_profile_id
                WHERE c.id = %(unit_id)s AND {VISIBLE}
            """, {"unit_id": unit_id, "viewer": viewer}).fetchone()
        if row is None:
            return None
        if sha256_text(row["source_code"]) != row["source_sha256"]:
            raise DatabaseError("Stored source failed its SHA-256 integrity check. Re-ingest the repository.")
        row["source_verified"] = True
        annotations = {}
        for perspective, column in VECTOR_COLUMNS.items():
            vector = vector_array(row.pop(column))
            annotation = {
                "text": row.pop(f"{perspective.value}_text"),
                "dimensions": len(vector),
                "vector_preview": vector[:5].tolist(),
            }
            if include_vectors:
                annotation["vector"] = vector.tolist()
            annotations[perspective.value] = annotation
        row["annotations"] = annotations
        return row
