"""Read back actual PostgreSQL rows and prove the ingestion storage contract."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from app.db import VECTOR_COLUMNS, Database, vector_array
from app.llm import OFFLINE_NOTICE, OfflineProvider
from app.models import sha256_text
from app.parsing import parse_repository


def vector_hash(vector: np.ndarray) -> str:
    return hashlib.sha256(np.asarray(vector_array(vector), dtype="<f4").tobytes()).hexdigest()


def snapshot_fingerprint(database: Database, repository_name: str) -> str:
    with database.connect() as conn:
        rows = conn.execute("""
            SELECT c.* FROM assistant.code_units c
            JOIN assistant.repositories r ON r.id = c.repository_id
            WHERE r.name = %s ORDER BY c.unit_key
        """, (repository_name,)).fetchall()
    payload = []
    for row in rows:
        payload.append({
            "id": str(row["id"]), "key": row["unit_key"], "source": row["source_sha256"],
            "context": row["context_sha256"], "profile": row["annotation_profile_id"],
            "indexed_at": row["indexed_at"].isoformat(),
            "vectors": [vector_hash(row[column]) for column in VECTOR_COLUMNS.values()],
        })
    return sha256_text(json.dumps(payload, sort_keys=True))


def verify_repository(database: Database, folder: str | Path, repository_name: str) -> dict:
    parsed = parse_repository(folder, database.settings)
    expected = {unit.unit_key: unit for unit in parsed.units}
    with database.connect() as conn:
        server = database.server_info(conn)
        repo = conn.execute("""
            SELECT r.*, p.provider, p.annotation_model, p.embedding_model, p.dimensions
            FROM assistant.repositories r
            LEFT JOIN assistant.annotation_profiles p ON p.id = r.active_profile_id
            WHERE r.name = %s
        """, (repository_name,)).fetchone()
        if repo is None:
            raise ValueError("Repository has not been ingested yet.")
        rows = conn.execute("""
            SELECT * FROM assistant.code_units WHERE repository_id = %s
            ORDER BY file_path, start_line
        """, (repo["id"],)).fetchall()
        indexes = conn.execute("""
            SELECT indexname, indexdef FROM pg_indexes
            WHERE schemaname = 'assistant' AND tablename = 'code_units'
                  AND indexdef LIKE '%%USING hnsw%%' ORDER BY indexname
        """).fetchall()
        enforced_columns = conn.execute("""
            SELECT column_name, is_nullable FROM information_schema.columns
            WHERE table_schema = 'assistant' AND table_name = 'code_units'
                  AND column_name IN ('source_code', 'behavior_text', 'errors_text', 'architecture_text',
                                      'behavior_vector', 'errors_vector', 'architecture_vector')
            ORDER BY column_name
        """).fetchall()
    checks = {
        "exact_function_count": len(rows) == len(expected),
        "same_function_keys": {row["unit_key"] for row in rows} == set(expected),
        "raw_source_matches_parser": True,
        "raw_source_hashes_match": True,
        "context_hashes_match": True,
        "all_three_texts_nonblank": True,
        "all_three_vectors_match_profile_dimensions": True,
        "all_vectors_finite_and_nonzero": True,
        "three_distinct_perspective_vectors_per_function": True,
        "single_active_annotation_profile": bool(rows),
        "three_hnsw_indexes_for_profile_dimensions": sum(f"vector({repo['dimensions']})" in item["indexdef"] for item in indexes) == 3,
        "source_and_six_annotations_enforced_not_null": (
            len(enforced_columns) == 7 and all(row["is_nullable"] == "NO" for row in enforced_columns)
        ),
    }
    offline = OfflineProvider() if repo["provider"] == "offline" else None
    offline_reproducible = True
    units = []
    for row in rows:
        unit = expected.get(row["unit_key"])
        checks["raw_source_matches_parser"] &= unit is not None and row["source_code"] == unit.source_code
        checks["raw_source_hashes_match"] &= sha256_text(row["source_code"]) == row["source_sha256"]
        checks["context_hashes_match"] &= sha256_text(row["context_text"]) == row["context_sha256"]
        checks["single_active_annotation_profile"] &= row["annotation_profile_id"] == repo["active_profile_id"]
        annotations = {}
        hashes = []
        texts = []
        vectors = []
        for perspective, column in VECTOR_COLUMNS.items():
            vector = vector_array(row[column])
            text = row[f"{perspective.value}_text"]
            finite = bool(np.isfinite(vector).all())
            norm = float(np.linalg.norm(vector))
            digest = vector_hash(vector)
            hashes.append(digest)
            texts.append(text)
            vectors.append(vector)
            checks["all_three_texts_nonblank"] &= bool(text.strip())
            checks["all_three_vectors_match_profile_dimensions"] &= vector.shape == (repo["dimensions"],)
            checks["all_vectors_finite_and_nonzero"] &= finite and norm > 0
            nonzero = np.flatnonzero(vector)[:5]
            annotations[perspective.value] = {
                "text": text, "dimensions": len(vector), "norm": round(norm, 6),
                "nonzero_components": int(np.count_nonzero(vector)), "vector_sha256": digest,
                "nonzero_preview": [{"index": int(i), "value": float(vector[i])} for i in nonzero],
            }
        checks["three_distinct_perspective_vectors_per_function"] &= len(set(hashes)) == 3
        if offline is not None:
            regenerated = offline.embed_texts(texts)
            offline_reproducible &= all(np.array_equal(a, b) for a, b in zip(vectors, regenerated, strict=True))
        entry = {
            "id": str(row["id"]), "file_path": row["file_path"], "qualname": row["qualname"],
            "lines": [row["start_line"], row["end_line"]], "source_sha256": row["source_sha256"],
            "annotations": annotations,
        }
        if row["qualname"] == "charge_order":
            entry["exact_raw_source_example"] = row["source_code"]
        units.append(entry)
    if offline is not None:
        checks["offline_vectors_reproduce_bit_for_bit"] = offline_reproducible
    return {
        "verified_at": datetime.now(UTC).isoformat(), "server": server,
        "repository": repository_name, "provider": repo["provider"],
        "annotation_model": repo["annotation_model"], "embedding_model": repo["embedding_model"],
        "annotation_profile_id": repo["active_profile_id"], "python_files": parsed.python_files,
        "code_units": len(rows), "perspective_texts": len(rows) * 3, "stored_vectors": len(rows) * 3,
        "dimensions_per_vector": repo["dimensions"], "checks": checks,
        "all_checks_passed": all(checks.values()), "hnsw_indexes": indexes,
        "notice": OFFLINE_NOTICE if offline else f"{repo['provider'].title()} annotations stored; this check does not evaluate semantic quality.",
        "units": units,
    }
