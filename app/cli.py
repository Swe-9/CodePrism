"""Local CLI for schema initialization, ingestion, inspection and verification."""

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

import psycopg

from app.agents.ingestion import IngestionError, ingest_repository
from app.agents.question_answering import ask_codebase
from app.db import Database, DatabaseError
from app.llm import ProviderError, build_provider
from app.models import AskRequest, Perspective
from app.parsing import ParseError
from app.settings import ConfigurationError, Settings
from app.verification import verify_repository


def print_json(value) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("db-init")
    commands.add_parser("stats")
    ask = commands.add_parser("ask")
    ask.add_argument("question")
    ask.add_argument("--repo", required=True)
    ask.add_argument("--perspective", choices=[item.value for item in Perspective])
    ask.add_argument("--top-k", type=int, default=4)
    ingest = commands.add_parser("ingest")
    ingest.add_argument("folder", type=Path)
    ingest.add_argument("--name")
    ingest.add_argument("--force", action="store_true", help="Regenerate even unchanged annotations")
    inspect = commands.add_parser("inspect")
    inspect.add_argument("unit_id", nargs="?", type=UUID)
    inspect.add_argument("--repo")
    inspect.add_argument("--qualname")
    inspect.add_argument("--include-vectors", action="store_true")
    verify = commands.add_parser("verify")
    verify.add_argument("folder", type=Path)
    verify.add_argument("--name", required=True)
    verify.add_argument("--report", type=Path)
    args = parser.parse_args()
    settings = Settings()
    database = Database(settings)
    provider = None
    try:
        if args.command == "db-init":
            print_json(database.initialize())
        elif args.command == "stats":
            print_json({"configured_mode": settings.provider_name, **database.stats()})
        elif args.command == "ask":
            provider = build_provider(settings)
            response = ask_codebase(AskRequest(
                question=args.question, repository=args.repo,
                perspective=args.perspective, top_k=args.top_k,
            ), database, provider)
            print_json(response.model_dump(mode="json"))
        elif args.command == "ingest":
            provider = build_provider(settings)
            summary = ingest_repository(
                args.folder, database, provider, name=args.name, force=args.force, settings=settings
            )
            print_json(summary.model_dump(mode="json"))
        elif args.command == "inspect":
            unit_id = args.unit_id
            if unit_id is None:
                if not args.repo or not args.qualname:
                    parser.error("inspect needs a unit UUID or both --repo and --qualname")
                candidates = [row for row in database.list_units(args.repo, limit=2000)
                              if row["qualname"] == args.qualname]
                if len(candidates) != 1:
                    raise ValueError("Function not found or ambiguous; use its code-unit UUID instead.")
                unit_id = candidates[0]["id"]
            unit = database.get_unit(unit_id, args.include_vectors)
            if unit is None:
                raise ValueError("Code unit not found.")
            print_json(unit)
        elif args.command == "verify":
            report = verify_repository(database, args.folder, args.name)
            if args.report:
                args.report.parent.mkdir(parents=True, exist_ok=True)
                args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
            print_json(report)
            return 0 if report["all_checks_passed"] else 1
        return 0
    except (ConfigurationError, DatabaseError, IngestionError, ParseError, ProviderError, ValueError) as exc:
        print_json({"error": str(exc)})
        return 1
    except psycopg.Error:
        print_json({"error": "PostgreSQL operation failed. Check the server and schema; no secrets are logged."})
        return 1
    finally:
        if provider is not None:
            provider.close()


if __name__ == "__main__":
    sys.exit(main())
