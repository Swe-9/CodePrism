"""Live Gemini smoke check against the running local app; never uses a mock.

Re-indexes only the bundled sample_repo, then asks three real questions.
Requires a saved Gemini key and a restarted server. Google quota/charges/data
terms apply. Reports do not contain credentials or raw provider exceptions.
"""

import json
from datetime import UTC, datetime

import httpx

from app.db import Database
from app.settings import PROJECT_ROOT, Settings
from app.verification import verify_repository

CASES = [
    ("What happens if the card processor takes too long while collecting money?", "errors", {"charge_order"}),
    ("Which functions use an in-memory store to keep login sessions?", "architecture", {"authenticate_user", "get_current_user", "revoke_session"}),
    ("How is a customer's purchase created from start to finish?", "behavior", {"create_order"}),
]


def main() -> int:
    settings = Settings()
    report = {"verified_at": datetime.now(UTC).isoformat(), "live": False, "passed": False, "cases": []}
    output = PROJECT_ROOT / "reports" / "gemini-live.json"
    try:
        if not settings.gemini_key:
            raise RuntimeError("No saved GEMINI_API_KEY (or GOOGLE_API_KEY). Save it in .env, restart ./run.sh start, then run ./run.sh gemini-demo.")
        with httpx.Client(base_url="http://127.0.0.1:8000", timeout=900, trust_env=False) as client:
            health_response = client.get("/api/health")
            health_response.raise_for_status()
            health = health_response.json()
            if health["configured_provider"] != "gemini":
                raise RuntimeError("The running app is not using Gemini. Restart it after saving .env.")
            report.update(provider="gemini", annotation_model=health["annotation_model"], embedding_model=health["embedding_model"], dimensions=health["dimensions"])
            print("Re-indexing sample_repo with Gemini; no fallback. This can take a few minutes with rate pacing.", flush=True)
            indexed = client.post("/api/reindex", json={"repository": "sample_repo"})
            if indexed.status_code != 200:
                raise RuntimeError(indexed.json().get("detail", "Live Gemini ingestion failed."))
            summary = indexed.json()
            if summary["provider"] != "gemini":
                raise RuntimeError("Refusing to label a non-Gemini index as live.")
            report["ingestion"] = summary
            report["live"] = True
            report["database_readback"] = verify_repository(Database(settings), PROJECT_ROOT / "sample_repo", "sample_repo")
            for question, perspective, expected in CASES:
                print("Asking: " + question, flush=True)
                response = client.post("/api/ask", json={"question": question, "repository": "sample_repo"})
                if response.status_code != 200:
                    raise RuntimeError(response.json().get("detail", "Live Gemini search failed."))
                data = response.json()
                checks = {
                    "gemini_provider": data["provider"] == "gemini",
                    "gemini_router": data["route"]["source"] == "gemini",
                    "expected_lens": data["route"]["perspective"] == perspective,
                    "expected_function_in_top_four": bool(expected & {hit["qualname"] for hit in data["hits"]}),
                    "source_hashes_verified": bool(data["hits"]) and all(hit["source_verified"] for hit in data["hits"]),
                    "cited_answer": data["status"] == "answered" and bool(data["answer"]["claims"]),
                }
                report["cases"].append({
                    "question": question, "checks": checks, "route": data["route"], "answer": data["answer"],
                    "hits": [{key: hit[key] for key in ("qualname", "file_path", "similarity", "embedding_dimensions")} for hit in data["hits"]],
                    "elapsed_ms": data["elapsed_ms"],
                })
            report["passed"] = report["database_readback"]["all_checks_passed"] and all(all(case["checks"].values()) for case in report["cases"])
    except RuntimeError as exc:
        report["error"] = str(exc)
    except (httpx.HTTPError, ValueError, KeyError):
        report["error"] = "The local app could not complete the live test. Check its health, schema and Gemini configuration."
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("live", "passed", "error") if key in report} | {"report": str(output)}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
