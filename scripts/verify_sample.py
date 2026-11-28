"""Ingest the sample twice and save a real database read-back report.

Uses the provider configured in .env. With a nonblank key this makes paid OpenAI
calls for changed functions; with a blank key it is a deterministic offline test.
"""

import argparse
import json
import subprocess
import sys

from app.agents.ingestion import ingest_repository
from app.db import Database
from app.llm import build_provider
from app.settings import PROJECT_ROOT, Settings
from app.verification import snapshot_fingerprint, verify_repository


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--restart-db", action="store_true",
        help="Also stop/start the project-local database and verify persistence (not for hosted DBs)",
    )
    args = parser.parse_args()
    settings = Settings()
    if args.restart_db and settings.database_url.get_secret_value().strip():
        parser.error("--restart-db only supports the project-local database, not DATABASE_URL.")
    database = Database(settings)
    provider = build_provider(settings)
    folder = PROJECT_ROOT / "sample_repo"
    try:
        first = ingest_repository(folder, database, provider, name="sample_repo")
        before = snapshot_fingerprint(database, "sample_repo")
        second = ingest_repository(folder, database, provider, name="sample_repo")
        after = snapshot_fingerprint(database, "sample_repo")
        report = verify_repository(database, folder, "sample_repo")
        report["first_ingestion"] = first.model_dump(mode="json")
        report["repeat_ingestion"] = second.model_dump(mode="json")
        report["checks"]["repeat_ingestion_no_duplicates_or_new_vectors"] = (
            second.created == second.updated == second.deleted == second.vectors_generated == 0
            and second.skipped == report["code_units"]
        )
        report["checks"]["repeat_preserves_ids_vectors_and_indexed_timestamps"] = before == after
        with database.connect() as conn:
            original = conn.execute("""
                SELECT summary FROM assistant.ingestion_runs
                WHERE repository_id = %s AND profile_id = %s AND status = 'succeeded'
                ORDER BY started_at LIMIT 1
            """, (first.repository_id, first.profile_id)).fetchone()
        report["initial_ingestion_for_profile"] = original["summary"]
        if args.restart_db:
            manager = PROJECT_ROOT / "scripts" / "postgres.py"
            for action in ("stop", "start"):
                subprocess.run([sys.executable, str(manager), action], check=True)
            persisted = verify_repository(database, folder, "sample_repo")
            report["checks"]["database_restart_preserves_snapshot"] = (
                snapshot_fingerprint(database, "sample_repo") == after
                and persisted["all_checks_passed"]
            )
        report["all_checks_passed"] = all(report["checks"].values())
        output = PROJECT_ROOT / "reports" / "ingestion.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
        print(json.dumps({
            "all_checks_passed": report["all_checks_passed"], "server": report["server"],
            "provider": report["provider"], "files": report["python_files"],
            "code_units": report["code_units"], "perspective_texts": report["perspective_texts"],
            "stored_vectors": report["stored_vectors"], "dimensions_per_vector": report["dimensions_per_vector"],
            "first_ingestion": report["first_ingestion"], "repeat_ingestion": report["repeat_ingestion"],
            "initial_ingestion_for_profile": report["initial_ingestion_for_profile"],
            "checks": report["checks"], "report": str(output), "notice": report["notice"],
        }, indent=2))
        return 0 if report["all_checks_passed"] else 1
    finally:
        provider.close()


if __name__ == "__main__":
    raise SystemExit(main())
