"""Static X-ray, annotation-mention heuristics, graph construction and playbooks (no DB)."""

import io
import tarfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.analysis import analyze_function, perspective_diff, sql_info, text_mentions
from app.github_import import (
    GitHubImportError,
    GitHubImportRequest,
    default_name,
    extract_python,
    parse_github_url,
)
from app.insights import build_insights
from app.llm import OfflineProvider
from app.parsing import parse_python, parse_repository
from app.settings import PROJECT_ROOT, Settings


def sample_insights():
    parsed = parse_repository(PROJECT_ROOT / "sample_repo")
    provider = OfflineProvider()
    units = []
    for unit in parsed.units:
        annotations = provider.generate_perspectives(unit)
        units.append({
            "id": uuid.uuid4(), "file_path": unit.file_path, "qualname": unit.qualname,
            "start_line": unit.start_line, "end_line": unit.end_line, "source_code": unit.source_code,
            "source_sha256": unit.source_sha256, "context_text": unit.context_text,
            "context_sha256": unit.context_sha256, "architecture_text": annotations.architecture,
            "errors_text": annotations.errors,
        })
    repository = {"id": uuid.uuid4(), "name": "sample", "root_path": "/tmp/sample", "active_profile_id": "p",
                  "last_ingested_at": datetime.now(UTC), "provider": "offline", "annotation_model": "m"}
    return build_insights(repository, units, Path("/tmp/no-data"))


@pytest.fixture(scope="module")
def insights():
    return sample_insights()


def functions_using(result, target):
    labels = {node["id"]: node.get("qualname") for node in result["graph"]["nodes"]}
    return {labels[edge["source"]] for edge in result["graph"]["edges"] if edge["target"] == target}


def xray_of(qualname):
    unit = next(unit for unit in parse_repository(PROJECT_ROOT / "sample_repo").units if unit.qualname == qualname)
    return analyze_function(unit.source_code, unit.start_line, unit.context_text)


def test_xray_resolves_dependencies_sql_raises_and_handler_coverage():
    x = xray_of("charge_order")
    assert {"postgresql", "payment_gateway", "http"} <= set(x["resources"])
    assert {table for statement in x["sql"] for table in statement["tables"]} == {"payments"}
    assert {item["status"] for item in x["raises"]} >= {400, 402, 409, 502, 504}
    post = next(call for call in x["calls"] if call["name"] == "gateway.post")
    assert post["guarded_by"] and post["has_timeout"]
    # Response objects are not re-counted as gateway calls.
    assert not any(call["name"] == "response.json" and call["resources"] for call in x["calls"])
    assert any(mark["kind"] == "raise" for marks in x["marks"].values() for mark in marks)
    declined = next(item for item in x["raises"] if item["status"] == 402)
    assert "402" in declined["when"]


def test_xray_reads_self_attributes_module_clients_and_entry_points():
    assert "smtp" in xray_of("EmailSender.send")["resources"]
    assert "celery" in xray_of("send_receipt_task")["resources"]
    assert any(entry["label"] == "HTTP POST /orders" for entry in xray_of("place_order")["entry_points"])
    swallow = xray_of("get_available_stock")["handlers"]
    assert swallow and all(handler["action"] == "swallows" for handler in swallow)


def test_methods_and_nested_functions_report_absolute_lines():
    source = "class A:\n    def run(self):\n        if self.x:\n            raise ValueError('x')\n"
    unit = parse_python(source, "a.py")[0]
    x = analyze_function(unit.source_code, unit.start_line, unit.context_text)
    assert x["raises"][0]["line"] == 4 and x["guards"][0]["line"] == 3


def test_sql_detection_requires_statement_structure():
    assert sql_info("Delete local backups older than a week") is None
    assert sql_info("Update the cache") is None
    assert sql_info("UPDATE stock SET available = 1 WHERE sku = $1")["tables"] == ["stock"]
    assert sql_info("INSERT INTO t (a) VALUES (1)")["tables"] == ["t"]
    assert sql_info("select x from unnest($1)")["tables"] == []


@pytest.mark.parametrize(("text", "expected"), [
    ("No Redis operations are visible here.", {"redis": "negated"}),
    ("It uses PostgreSQL, not Redis.", {"postgresql": "positive", "redis": "negated"}),
    ("Redis is not used.", {"redis": "negated"}),
    ("Uses an injected Redis client for caching.", {"redis": "positive"}),
    ("The module context also mentions a Redis read cache and asyncpg.", {"redis": "context", "postgresql": "context"}),
    ("Module/function imports provide context: import csv; import sqlite3.", {"sqlite": "context"}),
    ("While the broader module interacts with PostgreSQL and S3, this function is pure.", {"postgresql": "context", "s3": "context"}),
    ("No queries run here, though the surrounding module uses Redis.", {"redis": "context"}),
])
def test_annotation_mentions_distinguish_negation_and_context(text, expected):
    assert text_mentions(text) == expected


def test_perspective_diff_reports_unique_and_shared_terms():
    diff = perspective_diff({
        "behavior": "Charges the order through the gateway.",
        "errors": "Raises HTTP 402 when the gateway declines the order.",
        "architecture": "Calls the payment gateway and PostgreSQL for the order.",
    })
    assert "gateway" in diff["lenses"]["behavior"]["shared_all"]
    assert "402" in diff["lenses"]["errors"]["unique"]
    assert "postgresql" in diff["lenses"]["architecture"]["unique"]


def test_graph_highlights_every_function_connected_to_redis_and_payments(insights):
    redis = functions_using(insights, "res:redis")
    assert {"authenticate_user", "get_current_user", "revoke_session", "get_available_stock",
            "velocity_signal", "renew_subscription", "first_delivery"} <= redis
    assert "reserve_stock" not in redis  # Mentioned only as module context, not used.
    payments = functions_using(insights, "table:payments")
    assert {"charge_order", "refund_payment", "get_payment_status", "handle_refund", "load_ledger"} <= payments
    node = next(n for n in insights["graph"]["nodes"] if n["id"] == "res:redis")
    assert node["direct_functions"] == len(redis) and node["indirect_functions"] > 0


def test_graph_resolves_cross_module_calls(insights):
    labels = {node["id"]: node.get("qualname") for node in insights["graph"]["nodes"]}
    calls = {(labels[e["source"]], labels[e["target"]]) for e in insights["graph"]["edges"] if e["kind"] == "calls"}
    assert {("place_order", "create_order"), ("place_order", "assess_order"), ("send_invoice", "EmailSender.send"),
            ("reconcile_payments_task", "reconcile_day"), ("handle_event", "release_stock"),
            ("export_revenue_task", "ReportStore.between")} <= calls


def test_summary_and_playbooks_are_generated_from_code(insights):
    summary = insights["summary"]
    assert summary["counts"]["functions"] + summary["counts"]["sections"] == 132 and summary["counts"]["entry_points"] >= 10
    assert {"redis", "postgresql", "payment_gateway", "kafka", "s3"} <= {dep["id"] for dep in summary["dependencies"]}
    books = {book["id"]: book for book in insights["playbooks"]}
    redis = books["incident:redis"]
    assert redis["entry_points"] and redis["safeguards"] and "## Redis unavailable or slow" in redis["markdown"]
    assert any("swallow" in item["text"] or "ignores" in item["text"] for item in redis["behavior"])
    declined = books["failure:http:402"]
    assert {item["qualname"] for item in declined["occurrences"]} >= {"charge_order", "renew_subscription"}
    assert not any(key.startswith("failure:exc:retry") for key in books)


@pytest.mark.parametrize(("url", "owner", "repo", "ref", "subpath"), [
    ("pallets/itsdangerous", "pallets", "itsdangerous", None, ""),
    ("https://github.com/pallets/click.git", "pallets", "click", None, ""),
    ("https://github.com/pallets/click/tree/main/src/click", "pallets", "click", "main", "src/click"),
    ("github.com/a/b/blob/dev/pkg/mod.py", "a", "b", "dev", "pkg"),
    # Any open repository page imports the repository itself.
    ("https://github.com/pallets/click?tab=readme-ov-file#readme", "pallets", "click", None, ""),
    ("https://github.com/pallets/click/issues", "pallets", "click", None, ""),
    ("https://github.com/pallets/click/pull/2800/files", "pallets", "click", None, ""),
    ("https://github.com/pallets/click/releases/tag/8.1.7", "pallets", "click", "8.1.7", ""),
    ("https://github.com/pallets/click/commit/08b803cf32ceb2ae6a772c62d5da42757a897d44", "pallets", "click",
     "08b803cf32ceb2ae6a772c62d5da42757a897d44", ""),
    ("git@github.com:pallets/click.git", "pallets", "click", None, ""),
    ("<https://github.com/pallets/click>", "pallets", "click", None, ""),
])
def test_github_url_parsing(url, owner, repo, ref, subpath):
    target = parse_github_url(url)
    assert (target.owner, target.repo, target.ref, target.subpath) == (owner, repo, ref, subpath)


@pytest.mark.parametrize("url", [
    "https://gitlab.com/a/b", "https://github.com/a", "http://user:pw@github.com/a/b",
    "https://github.com/a/b/tree/main/../etc", "https://github.com.evil.com/a/b", "file:///etc/passwd",
])
def test_github_url_rejects_other_hosts_and_unsafe_paths(url):
    with pytest.raises(GitHubImportError):
        parse_github_url(url)


def test_github_default_project_name():
    assert default_name(parse_github_url("https://github.com/pallets/click/tree/main/src/click")) == "gh-pallets-click-src-click"


def tarball(members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT,
                      pax_headers={"comment": "a" * 40}) as tar:
        for name, data, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(info)
    buffer.seek(0)
    return buffer


def test_archive_extraction_writes_only_safe_python(tmp_path):
    archive = tarball([
        ("repo-HEAD/pkg/core.py", b"def ok():\n    return 1\n", "file"),
        ("repo-HEAD/pkg/link.py", b"", "symlink"),
        ("repo-HEAD/../escape.py", b"def bad(): pass\n", "file"),
        ("repo-HEAD/.hidden/x.py", b"def hidden(): pass\n", "file"),
        ("repo-HEAD/node_modules/x.py", b"def dep(): pass\n", "file"),
        ("repo-HEAD/tests/test_core.py", b"def test_ok(): pass\n", "file"),
        ("repo-HEAD/legacy.py", b"print 'python 2'\n", "file"),
        ("repo-HEAD/README.md", b"# hi", "file"),
    ])
    report = extract_python(archive, tmp_path, "", False, Settings(_env_file=None))
    written = sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file())
    assert written == ["README.md", "pkg/core.py"]  # docs are indexed; README.md is markdown
    assert report["commit"] == "a" * 40 and report["functions"] == 1  # the tiny README is below the chunk minimum
    assert report["languages"] == {"python": 1, "markdown": 1}
    assert report["skipped_tests"] == 1 and report["skipped_unparsable"] == ["legacy.py"]
    assert not (tmp_path.parent / "escape.py").exists()


def test_archive_subfolder_and_request_validation(tmp_path):
    archive = tarball([("r-main/src/pkg/a.py", b"def a():\n    return 1\n", "file"),
                       ("r-main/other.py", b"def b():\n    return 2\n", "file")])
    report = extract_python(archive, tmp_path, "src/pkg", False, Settings(_env_file=None))
    assert report["subpath_found"] and (tmp_path / "a.py").is_file() and not (tmp_path / "other.py").exists()
    with pytest.raises(ValueError):
        GitHubImportRequest(url="https://github.com/a/b", commit="not-a-sha")
