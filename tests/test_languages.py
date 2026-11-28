"""Multi-language indexing: function extraction, chunk fallback, X-ray facts, safety filters."""

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.analysis import analyze_function
from app.insights import build_insights
from app.languages import grammar_status, is_supported, language_for, parse_source, skip_reason
from app.llm import OfflineProvider
from app.parsing import parse_repository
from app.settings import PROJECT_ROOT

CASES = {
    "svc.js": ("javascript", '''import axios from "axios";
/** Charge a card. */
export async function charge(order) {
  if (!order) throw new Error("order required");
  try {
    return await axios.post("/charges", order, { timeout: 5000 });
  } catch (error) {
    throw new HttpError(502, "Gateway failed");
  }
}
const double = (value) => {
  return value * 2;
};
class Cart {
  add(item) {
    this.items.push(item);
  }
}
app.get("/health", (req, res) => {
  res.status(503).json({ ok: false });
});
''', {"charge", "double", "Cart.add", "GET /health"}),
    "svc.ts": ("typescript", '''export class Orders {
  constructor(private readonly db: Pool) {}
  async find(id: string): Promise<Order | null> {
    const { rows } = await this.db.query("SELECT * FROM orders WHERE id = $1", [id]);
    return rows[0] ?? null;
  }
}
export const total = (lines: Line[]): number => {
  return lines.reduce((sum, line) => sum + line.price, 0);
};
''', {"Orders.constructor", "Orders.find", "total"}),
    "svc.go": ("go", '''package svc

import "errors"

// Find loads a user.
func Find(id string) (*User, error) {
	if id == "" {
		return nil, errors.New("id required")
	}
	return &User{ID: id}, nil
}

func (s *Store) Save(u *User) error {
	return s.db.Save(u)
}
''', {"Find", "Store.Save"}),
    "Svc.java": ("java", '''public class Svc {
    public Svc() {}
    @GetMapping("/users/{id}")
    public User get(String id) throws NotFound {
        try {
            return repo.find(id);
        } catch (SQLException error) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "db down");
        }
    }
}
''', {"Svc.Svc", "Svc.get"}),
    "svc.rs": ("rust", '''pub fn parse(input: &str) -> Result<u32, ParseError> {
    let value = input.trim().parse::<u32>()?;
    Ok(value)
}
impl Store {
    pub fn get(&self, key: &str) -> Option<&str> {
        self.map.get(key).map(|v| v.as_str())
    }
}
''', {"parse", "Store.get"}),
    "svc.rb": ("ruby", '''class Billing
  def charge(amount)
    raise ArgumentError, "amount must be positive" if amount <= 0
    gateway.charge(amount)
  rescue Timeout::Error
    nil
  end

  def self.default
    new
  end
end
''', {"Billing.charge", "Billing.self.default"}),
    "svc.php": ("php", '''<?php
class Users {
    public function find($id) {
        if (!$id) { throw new InvalidArgumentException("id"); }
        return $this->db->query("SELECT * FROM users WHERE id = ?", [$id]);
    }
}
function helper($x) { return $x * 2; }
''', {"Users.find", "helper"}),
    "Svc.cs": ("csharp", '''namespace Shop {
  public class Svc {
    public Svc() {}
    public int Total(int a, int b) { return a + b; }
  }
}
''', {"Shop.Svc.Svc", "Shop.Svc.Total"}),
    "svc.cpp": ("cpp", '''#include <string>
int add(int a, int b) { return a + b; }
struct Box { int area() { return w * h; } };
void Box::grow() { w++; }
''', {"add", "Box.area", "Box.grow"}),
    "svc.kt": ("kotlin", '''class Svc {
    fun total(a: Int, b: Int): Int = a + b
}
fun fail() { throw IllegalStateException("nope") }
''', {"Svc.total", "fail"}),
}


def test_every_bundled_grammar_loads():
    status = grammar_status()
    assert status and all(status.values()), status


@pytest.mark.parametrize("path", sorted(CASES))
def test_functions_are_extracted_with_exact_lines(path):
    language, source, expected = CASES[path]
    units = parse_source(source, path)
    names = {unit.qualname for unit in units if " \u00a7 " not in unit.qualname}
    assert expected <= names, names
    lines = source.splitlines(keepends=True)
    for unit in units:
        assert unit.language == language
        assert unit.source_code == "".join(lines[unit.start_line - 1:unit.end_line])
        assert unit.end_line >= unit.start_line >= 1


def test_js_facts_doc_and_route_names():
    units = {unit.qualname: unit for unit in parse_source(CASES["svc.js"][1], "svc.js")}
    charge = units["charge"]
    assert charge.facts.docstring == "Charge a card."
    assert "axios.post" in charge.facts.calls
    assert any("order required" in item for item in charge.facts.raises)
    assert charge.facts.catches == ["error"]
    assert 'import axios from "axios";' in charge.context_text


def test_xray_detects_dependencies_statuses_and_handlers_across_languages():
    js = next(unit for unit in parse_source(CASES["svc.js"][1], "svc.js") if unit.qualname == "charge")
    x = analyze_function(js.source_code, js.start_line, js.context_text, js.language)
    assert "http" in x["resources"]
    post = next(call for call in x["calls"] if call["name"] == "axios.post")
    assert post["guarded_by"] and post["has_timeout"]
    assert 502 in {item["status"] for item in x["raises"]}
    route = next(unit for unit in parse_source(CASES["svc.js"][1], "svc.js") if unit.qualname == "GET /health")
    xr = analyze_function(route.source_code, route.start_line, route.context_text, route.language)
    assert 503 in {item["status"] for item in xr["raises"]}
    java = next(unit for unit in parse_source(CASES["Svc.java"][1], "Svc.java") if unit.qualname == "Svc.get")
    xj = analyze_function(java.source_code, java.start_line, java.context_text, java.language)
    assert {"kind": "http", "label": "HTTP GET /users/{id}"} in xj["entry_points"]
    assert 503 in {item["status"] for item in xj["raises"]}
    assert xj["handlers"][0]["action"] == "converts"
    ts = next(unit for unit in parse_source(CASES["svc.ts"][1], "svc.ts") if unit.qualname == "Orders.find")
    xt = analyze_function(ts.source_code, ts.start_line, ts.context_text, ts.language)
    assert {table for item in xt["sql"] for table in item["tables"]} == {"orders"}


def test_docs_and_config_become_sections():
    markdown = "# Guide\n\nIntro paragraph long enough to keep.\n\n## Redis outage\n\nLogin fails with HTTP 503 while Redis is down.\n"
    units = parse_source(markdown, "docs/GUIDE.md")
    assert [unit.qualname for unit in units] == ["GUIDE.md \u00a7 Guide", "GUIDE.md \u00a7 Redis outage"]
    assert all(unit.language == "markdown" for unit in units)
    yaml_units = parse_source("services:\n  db:\n    image: postgres\n  cache:\n    image: redis\n", "compose.yml")
    assert yaml_units and yaml_units[0].language == "yaml"
    assert language_for("Dockerfile") == "dockerfile" and language_for("Makefile") == "makefile"


@pytest.mark.parametrize("path", [
    ".env", "config/.env.production", "secrets.yaml", "aws-credentials.json", "id_rsa", "server.key", "cert.pem",
    "prod.tfvars", "package-lock.json", "yarn.lock", "dist/app.min.js", "app.js.map", "image.png",
])
def test_secret_lock_and_binary_files_are_never_indexed(path):
    assert not is_supported(path)


def test_files_containing_keys_are_skipped_even_with_a_safe_name():
    assert skip_reason("config.yml", "aws_key: AKIAABCDEFGHIJKLMNOP\n")
    assert skip_reason("deploy.sh", "-----BEGIN RSA PRIVATE KEY-----\nabc\n")
    assert skip_reason("big.json", "[" + "1," * 200_000 + "1]")
    assert skip_reason("app.js", "const x = 1;\n") is None


def test_sample_repo_is_polyglot_and_the_map_links_across_languages():
    parsed = parse_repository(PROJECT_ROOT / "sample_repo")
    assert {"python", "typescript", "go", "java", "rust", "markdown", "yaml"} <= set(parsed.languages)
    provider = OfflineProvider()
    units = []
    for unit in parsed.units:
        notes = provider.generate_perspectives(unit)
        units.append({
            "id": uuid.uuid4(), "file_path": unit.file_path, "qualname": unit.qualname, "language": unit.language,
            "start_line": unit.start_line, "end_line": unit.end_line, "source_code": unit.source_code,
            "source_sha256": unit.source_sha256, "context_text": unit.context_text, "context_sha256": unit.context_sha256,
            "architecture_text": notes.architecture, "errors_text": notes.errors,
        })
    repository = {"id": uuid.uuid4(), "name": "poly", "root_path": "/tmp/poly", "active_profile_id": "p",
                  "last_ingested_at": datetime.now(UTC), "provider": "offline", "annotation_model": "m"}
    result = build_insights(repository, units, Path("/tmp/no-data"))
    labels = {node["id"]: node.get("qualname") for node in result["graph"]["nodes"]}
    redis = {labels[edge["source"]] for edge in result["graph"]["edges"] if edge["target"] == "res:redis"}
    assert {"loadPriceList", "Limiter.Allow", "Health", "authenticate_user"} <= redis  # TS + Go + Python
    payments = {labels[edge["source"]] for edge in result["graph"]["edges"] if edge["target"] == "table:payments"}
    assert {"chargeCart", "LedgerService.orderTotal", "charge_order"} <= payments  # TS + Java + Python
    calls = {(labels[e["source"]], labels[e["target"]]) for e in result["graph"]["edges"] if e["kind"] == "calls"}
    assert {("chargeCart", "quoteCart"), ("POST /checkout", "chargeCart")} <= calls  # cross-file TS import
    summary = result["summary"]
    assert summary["counts"]["languages"] >= 7 and summary["counts"]["sections"] > 0
    assert "Go" in summary["headline"] and "TypeScript" in summary["headline"]
    assert result["graph"]["unanalyzed"] == []
