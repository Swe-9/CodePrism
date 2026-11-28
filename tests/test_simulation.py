"""Simulate change / outage: traversal, containment, chains, scoring and the API."""

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.insights import build_insights
from app.llm import OfflineProvider
from app.main import create_app
from app.parsing import parse_repository
from app.settings import PROJECT_ROOT
from app.simulation import simulate, simulation_markdown


@pytest.fixture(scope="module")
def ctx():
    parsed = parse_repository(PROJECT_ROOT / "sample_repo")
    provider = OfflineProvider()
    units = []
    for unit in parsed.units:
        notes = provider.generate_perspectives(unit)
        units.append({
            "id": uuid.uuid4(), "file_path": unit.file_path, "qualname": unit.qualname, "language": unit.language,
            "start_line": unit.start_line, "end_line": unit.end_line, "source_code": unit.source_code,
            "source_sha256": unit.source_sha256, "context_text": unit.context_text, "context_sha256": unit.context_sha256,
            "architecture_text": notes.architecture, "errors_text": notes.errors, "behavior_text": notes.behavior,
        })
    repository = {"id": uuid.uuid4(), "name": "sim", "root_path": "/tmp/sim", "active_profile_id": "p",
                  "last_ingested_at": datetime.now(UTC), "provider": "offline", "annotation_model": "m"}
    return build_insights(repository, units, Path("/tmp/no-data"))["_context"]


def by_name(result):
    return {item["qualname"]: item for item in result["affected"]}


def function_id(ctx, qualname):
    return next(node_id for node_id, node in ctx["nodes"].items() if node.get("qualname") == qualname)


def test_redis_outage_finds_users_across_languages_and_explains_each(ctx):
    result = simulate(ctx, "res:redis", "outage")
    affected = by_name(result)
    assert {"authenticate_user", "get_current_user", "loadPriceList", "Limiter.Allow", "Health"} <= set(affected)
    # Code-level containment: RedisError is caught and converted to an explicit 503.
    assert affected["authenticate_user"]["outcome"]["verdict"] == "converts"
    assert affected["authenticate_user"]["outcome"]["status"] == 503
    # Fallbacks stop the cascade.
    assert affected["get_available_stock"]["outcome"]["verdict"] == "contained"
    # Each step carries its stored errors and behavior annotations.
    assert all(item["errors"] and item["behavior"] for item in affected.values())
    # Docs/config are listed separately, not counted as code impact.
    assert {"RUNBOOK.md \u00a7 Redis outage"} <= {ref["qualname"] for ref in result["references"]}
    assert not any(" \u00a7 " in name and "module setup" not in name for name in affected if name.endswith("outage"))


def test_errors_cascade_through_callers_to_entry_points(ctx):
    result = simulate(ctx, "res:redis", "outage")
    affected = by_name(result)
    place = affected["place_order"]
    assert place["depth"] == 2 and place["via"] == "get_current_user"
    assert place["outcome"]["status"] == 503  # the converted 503 propagates up the chain
    chain = next(chain for chain in result["chains"] if [s["qualname"] for s in chain["steps"]] == ["get_current_user", "place_order"])
    assert chain["ends"] == "user" and chain["summary"] == "Redis \u2192 get_current_user \u2192 place_order"
    assert any(entry["label"] == "HTTP POST /orders" for entry in result["entry_points"])
    assert any("HTTP 503" in line for line in result["user_impact"])


def test_impact_level_is_coarse_explainable_and_scenario_sensitive(ctx):
    outage = simulate(ctx, "res:redis", "outage")
    latency = simulate(ctx, "res:redis", "latency")
    assert outage["risk"]["level"] in {"low", "medium", "high"}  # three bands, no 0-100 headline
    assert "score" not in outage["risk"]
    assert 0 <= latency["risk"]["heuristic_score"] < outage["risk"]["heuristic_score"] <= 100
    total = sum(factor["points"] for factor in outage["risk"]["factors"])
    assert max(0, min(100, total)) == outage["risk"]["heuristic_score"]
    assert any("entry point" in factor["label"] for factor in outage["risk"]["factors"])
    assert outage["risk"]["confidence"]["level"] in {"low", "medium", "high"} and outage["risk"]["confidence"]["reason"]


def test_blind_spots_surface_what_static_analysis_cannot_see(ctx):
    redis = simulate(ctx, "res:redis", "outage")
    kinds = {spot["kind"]: spot for spot in redis["blind_spots"]}
    # (Offline annotations never claim dependencies on their own; see the annotation-only test below.)
    # Non-Python steps are marked as less precisely analysed.
    assert {"Limiter.Allow", "loadPriceList"} <= {item["qualname"] for item in kinds["lighter_analysis"]["items"]}
    # 'Unhandled' at an entry point may still be caught by framework middleware.
    assert "framework_handlers" in kinds
    # Chains that end at a function with no visible callers are flagged; ones whose callers are
    # reached by another chain are not.
    dead = {item["qualname"] for item in kinds["dead_ends"]["items"]}
    assert "Limiter.Allow" in dead and "authenticate_user" not in dead
    # A generic category is called out.
    assert "generic_target" in {spot["kind"] for spot in simulate(ctx, "res:http", "outage")["blind_spots"]}
    # A fully visible, code-backed chain gets high confidence.
    assert simulate(ctx, function_id(ctx, "get_current_user"), "outage")["risk"]["confidence"]["level"] == "high"


def test_table_schema_change_and_function_targets(ctx):
    table = simulate(ctx, "table:payments", "schema_change")
    assert {"charge_order", "refund_payment", "chargeCart", "LedgerService.orderTotal"} <= set(by_name(table))
    assert any("same release" in line for line in table["user_impact"])
    assert any("two steps" in rec["text"] for rec in table["recommendations"])
    changed = simulate(ctx, function_id(ctx, "get_current_user"), "schema_change")
    assert {"place_order", "read_order", "delete_order", "refund"} <= set(by_name(changed))
    quote = simulate(ctx, function_id(ctx, "quoteCart"), "bad_data")
    assert [step["qualname"] for step in quote["chains"][0]["steps"]] == ["chargeCart", "POST /checkout"]


def test_function_with_no_visible_callers_is_unknown_not_low(ctx):
    result = simulate(ctx, function_id(ctx, "charge_order"), "outage")
    assert result["counts"]["direct"] == 0
    assert result["risk"]["level"] == "unknown" and result["risk"]["confidence"]["level"] == "low"
    spot = next(spot for spot in result["blind_spots"] if spot["kind"] == "no_callers")
    assert spot["severity"] == "high" and "not low" in spot["text"]
    assert result["user_impact"][0].startswith("Unknown:")


def test_markdown_report_and_validation(ctx):
    markdown = simulation_markdown(simulate(ctx, "res:redis", "outage"), "sim")
    assert markdown.startswith("## Impact analysis (static): Redis is down") and "### Cascading error chains" in markdown
    assert "*Confidence:*" in markdown and "### What this analysis can't see" in markdown and "/100" not in markdown
    with pytest.raises(KeyError):
        simulate(ctx, "res:not-a-service", "outage")
    with pytest.raises(ValueError):
        simulate(ctx, "res:redis", "meteor")


SERVICE = '''from redis.asyncio import Redis
from redis.exceptions import RedisError
from fastapi import APIRouter, HTTPException

router = APIRouter()


async def read_session(token: str, cache: Redis) -> dict:
    value = await cache.get(f"session:{token}")
    return {"token": token, "value": value}


@router.get("/me")
async def me(token: str, cache: Redis) -> dict:
    return await read_session(token, cache)


async def cached_flag(cache: Redis) -> bool:
    try:
        return bool(await cache.get("flag"))
    except RedisError:
        return False
'''


@pytest.mark.integration
def test_simulate_api(database, repo_name, tmp_path):
    (tmp_path / "service.py").write_text(SERVICE)
    config = database.settings.model_copy(update={"ingest_root": tmp_path})
    with TestClient(create_app(config, database, OfflineProvider())) as client:
        client.post("/api/ingest", json={"folder": str(tmp_path), "name": repo_name}).raise_for_status()
        response = client.post(f"/api/repos/{repo_name}/simulate", json={"target": "res:redis", "scenario": "outage"})
        assert response.status_code == 200, response.text
        data = response.json()
        affected = {item["qualname"]: item for item in data["affected"]}
        assert affected["read_session"]["outcome"]["verdict"] == "propagates"
        assert affected["me"]["depth"] == 2 and affected["me"]["entry_points"] == ["HTTP GET /me"]
        assert affected["cached_flag"]["outcome"]["verdict"] == "contained"
        assert data["chains"][0]["summary"] == "Redis \u2192 read_session \u2192 me" and data["chains"][0]["ends"] == "user"
        assert data["risk"]["level"] in {"low", "medium", "high"} and data["risk"]["factors"]
        assert data["risk"]["confidence"]["level"] and isinstance(data["blind_spots"], list)
        markdown = client.post(f"/api/repos/{repo_name}/simulate.md", json={"target": "res:redis"})
        assert markdown.status_code == 200 and "Redis \u2192 read_session \u2192 me" in markdown.text
        assert client.post(f"/api/repos/{repo_name}/simulate", json={"target": "res:kafka"}).status_code == 404
        assert client.post(f"/api/repos/{repo_name}/simulate", json={"target": "res:redis", "scenario": "x"}).status_code == 422


def test_annotation_only_matches_are_flagged_and_lower_confidence(ctx):
    # An AI annotation that claims Redis for a function whose code never touches it.
    uid = function_id(ctx, "top_products")
    original = ctx["unit_by_id"][uid]["architecture_text"]
    ctx["unit_by_id"][uid]["architecture_text"] = "It reads cached product rankings from a Redis cache."
    try:
        result = simulate(ctx, "res:redis", "outage")
    finally:
        ctx["unit_by_id"][uid]["architecture_text"] = original
    spot = next(spot for spot in result["blind_spots"] if spot["kind"] == "annotation_only")
    assert "top_products" in {item["qualname"] for item in spot["items"]}
    assert "AI-written" in spot["text"]
