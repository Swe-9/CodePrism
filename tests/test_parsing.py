
import pytest

from app.models import sha256_text
from app.parsing import ParseError, parse_python, parse_repository
from app.settings import PROJECT_ROOT, Settings


def test_decorators_async_and_exact_crlf_source():
    text = 'import asyncio\r\n\r\n@cache(ttl=5)\r\nasync def fetch():\r\n    # keep this spacing\r\n    return  42  # inline comment\r\n'
    unit = parse_python(text, "service.py")[0]
    assert unit.source_code == "".join(text.splitlines(keepends=True)[2:])
    assert (unit.start_line, unit.end_line) == (3, 6)
    assert unit.facts.signature == "async def fetch()"
    assert unit.source_sha256 == sha256_text(unit.source_code)


def test_methods_nested_functions_and_no_inherited_error_facts():
    units = parse_python(
        'class Service:\n'
        '    def outer(self):\n'
        '        def inner():\n'
        '            raise RuntimeError("inner only")\n'
        '        return inner()\n',
        "service.py",
    )
    assert [unit.qualname for unit in units] == ["Service.outer", "Service.outer.<locals>.inner"]
    assert units[0].facts.raises == []
    assert "RuntimeError" in units[1].facts.raises[0]
    assert units[0].source_code.startswith("    def outer")


def test_duplicate_definitions_have_distinct_keys():
    units = parse_python("def run(): return 1\ndef run(): return 2\n", "x.py")
    assert len(units) == 2
    assert units[0].qualname == units[1].qualname
    assert units[0].unit_key != units[1].unit_key


def test_logical_identity_survives_line_moves():
    before = parse_python("def run():\n    return 1\n", "x.py")[0]
    after = parse_python("\n\n\ndef run():\n    return 1\n", "x.py")[0]
    assert before.unit_key == after.unit_key
    assert before.source_sha256 == after.source_sha256
    assert before.start_line != after.start_line


def test_imports_globals_and_class_initializer_are_context():
    text = (
        'from redis import Redis\nCACHE_TTL = 60\n'
        'class Service:\n'
        '    def __init__(self):\n        self.cache = Redis()\n'
        '    def read(self, key):\n        return self.cache.get(key)\n'
    )
    unit = parse_python(text, "x.py")[-1]
    assert "from redis import Redis" in unit.context_text
    assert "CACHE_TTL = 60" in unit.context_text
    assert "self.cache = Redis()" in unit.context_text
    assert unit.facts.calls == ["self.cache.get"]


def test_changed_module_dependency_changes_context_hash():
    a = parse_python('URL = "https://old.invalid"\ndef call(): return client.get(URL)\n', "x.py")[0]
    b = parse_python('URL = "https://new.invalid"\ndef call(): return client.get(URL)\n', "x.py")[0]
    assert a.source_sha256 == b.source_sha256
    assert a.context_sha256 != b.context_sha256


def test_repository_is_never_executed(tmp_path):
    marker = tmp_path / "executed"
    (tmp_path / "service.py").write_text(
        f'from pathlib import Path\nPath({str(marker)!r}).touch()\nraise RuntimeError("do not run")\n'
        'def hello(): return "hello"\n', encoding="utf-8",
    )
    parsed = parse_repository(tmp_path)
    assert len(parsed.units) == 1
    assert not marker.exists()


def test_ignores_hidden_venv_symlinks_and_reports_unsupported(tmp_path):
    (tmp_path / "service.py").write_text("def hello(): return 1\n")
    (tmp_path / ".env").write_text("SECRET=do-not-index")
    (tmp_path / "client.ts").write_text("function hello() { return 1; }")  # now indexed too
    (tmp_path / "image.bin").write_bytes(b"\x00\x01")
    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "bad.py").write_text("invalid syntax here")
    (tmp_path / "link.py").symlink_to(tmp_path / "service.py")
    parsed = parse_repository(tmp_path)
    assert sorted((unit.file_path, unit.language) for unit in parsed.units) == [
        ("client.ts", "typescript"), ("service.py", "python")]
    assert parsed.unsupported_files == ["image.bin"]
    assert parsed.ignored_files == 2
    assert parsed.languages == {"python": 1, "typescript": 1}


def test_encoding_cookie_preserves_non_utf8_text(tmp_path):
    (tmp_path / "x.py").write_bytes('# coding: latin-1\ndef cafe():\n    return "caf\xe9"\n'.encode("latin-1"))
    unit = parse_repository(tmp_path).units[0]
    assert '"café"' in unit.source_code
    assert unit.source_sha256 == sha256_text(unit.source_code)


def test_parse_failure_does_not_return_partial_repository(tmp_path):
    (tmp_path / "good.py").write_text("def good(): return 1\n")
    (tmp_path / "bad.py").write_text("def broken(:\n")
    with pytest.raises(ParseError, match="no code snapshot was changed"):
        parse_repository(tmp_path)


@pytest.mark.parametrize("setting,value", [
    ("max_source_file_bytes", 10), ("max_function_chars", 10),
    ("max_repository_files", 1), ("max_repository_units", 1),
])
def test_repository_limits_are_enforced(tmp_path, setting, value):
    (tmp_path / "one.py").write_text("def one():\n    return 123\n")
    (tmp_path / "two.py").write_text("def two():\n    return 456\n")
    config = Settings(_env_file=None, **{setting: value})
    with pytest.raises(ParseError):
        parse_repository(tmp_path, config)


def test_missing_empty_and_symlink_roots_are_rejected(tmp_path):
    with pytest.raises(ParseError, match="does not exist"):
        parse_repository(tmp_path / "missing")
    with pytest.raises(ParseError, match="No indexable code"):
        parse_repository(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ParseError, match="symbolic link"):
        parse_repository(link)


SAMPLE_FILES, SAMPLE_UNITS = 29, 132  # 22 Python + 7 polyglot (TS, Go, Java, Rust, Markdown, YAML)


def test_sample_has_varied_files_and_functions():
    parsed = parse_repository(PROJECT_ROOT / "sample_repo")
    assert parsed.python_files == SAMPLE_FILES
    assert len(parsed.units) == SAMPLE_UNITS
    assert sum(unit.language == "python" for unit in parsed.units) == 107
    files = {unit.file_path for unit in parsed.units if unit.language == "python"}
    assert {
        "auth.py", "payments.py", "orders.py", "inventory.py", "notifications.py",
        "shipping.py", "analytics.py", "webhooks.py", "utils/cache.py", "cli/backup.py",
        "api/routes.py", "billing/invoices.py", "billing/subscriptions.py", "events/order_events.py",
        "fraud/risk.py", "search/indexer.py", "storage/documents.py", "workers/tasks.py",
        "geo/geocoding.py", "admin/audit.py", "reconciliation.py",
    } == files
    charge = next(unit for unit in parsed.units if unit.qualname == "charge_order")
    assert any("HTTP status 402" in fact for fact in charge.facts.raises)
    assert "gateway.post" in charge.facts.calls
    qualnames = {unit.qualname for unit in parsed.units}
    # Variety: methods, sync code, decorators with nested closures, dataclass methods, properties.
    assert {"EmailSender.send", "TTLCache.get", "Parcel.billable_weight", "read_sales_csv", "Proration.net"} <= qualnames
    assert "retry_with_backoff.<locals>.decorate.<locals>.wrapper" in qualnames
