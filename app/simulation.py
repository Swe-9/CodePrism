"""Static impact analysis: what breaks if a service, table or function fails or changes.

Given a target (a service such as Redis, a database table, or one function) and a scenario,
the analysis:

1. Finds every function that references the target: in its stored *architecture* annotation,
   in its exact raw source (identifiers, SQL strings, call names) and through the static graph.
2. Walks callers outward through resolved calls (breadth first, bounded depth). At each hop it
   uses the caller's own code (try/except around the call, fallbacks, re-raises) to decide
   whether the failure is contained there or keeps propagating.
3. Pulls each affected function's stored *errors* and *behavior* annotations, plus the code's
   own raises/handlers, to explain what the user will experience.
4. Rates the impact low / medium / high from listed factors, states its own *confidence*, and
   reports *blind spots*: what static analysis cannot see (no visible callers, dynamic dispatch,
   framework error handlers, annotation-only matches, lighter non-Python analysis, depth limits).

Nothing is executed and no model is called: this is static reasoning over the indexed snapshot,
not a simulation or a runtime fault-injection test. The internal factor weights are uncalibrated
heuristics, so the number behind the level is returned only as ``heuristic_score`` and is not
shown in the dashboard.
"""

from __future__ import annotations

import re
from collections import deque

from app.analysis import RESOURCE_BY_ID, text_mentions
from app.languages import SPECS as LANGUAGE_SPECS

CODE_LANGUAGES = {"python", *(spec.id for spec in LANGUAGE_SPECS if spec.kind == "code")}

SCENARIOS = {
    "outage": {
        "label": "Outage", "verb": "is down",
        "resource": "connections fail or time out", "table": "queries against it fail (locked, dropped or unreachable)",
        "function": "raises an unexpected error",
    },
    "latency": {
        "label": "Slowdown", "verb": "is slow",
        "resource": "calls take many seconds", "table": "queries are slow or blocked by locks",
        "function": "takes far longer than usual",
    },
    "schema_change": {
        "label": "Schema / contract change", "verb": "changes shape",
        "resource": "its API contract or responses change", "table": "a column is renamed, dropped or retyped",
        "function": "its signature or return value changes",
    },
    "bad_data": {
        "label": "Bad data", "verb": "returns bad data",
        "resource": "it returns stale, empty or malformed data", "table": "rows contain unexpected or missing values",
        "function": "returns wrong or malformed data",
    },
}
MAX_DEPTH = 6
MAX_AFFECTED = 300
# How hard each scenario hits: an outage breaks requests outright; a slowdown mostly degrades them
# (unless there is no timeout); contract/data changes break silently and are scored on exposure.
SCENARIO_WEIGHT = {"outage": 1.0, "latency": 0.7, "schema_change": 0.9, "bad_data": 0.85}
CRITICAL_PATHS = (
    ("payments", re.compile(r"\b(payment|charge|refund|invoice|billing|ledger|settlement|subscription|stripe|gateway)", re.I)),
    ("auth", re.compile(r"\b(auth|login|session|token|password|credential|permission|role)", re.I)),
    ("orders", re.compile(r"\b(order|checkout|cart|inventory|stock|reservation)", re.I)),
    ("data integrity", re.compile(r"\b(insert|update|delete|write|commit|transaction|migrat|backup)", re.I)),
)
ERROR_SIGNAL = re.compile(r"\b([45]\d\d)\b|(\w+(?:Error|Exception))", re.I)
CONTAINS_ACTIONS = {"swallows", "fallback", "logs", "handles"}
GRAPH_ONLY_RESOURCES = {"database", "sql", "http"}
# Schema-migration / tooling code is not on a request path; it is listed separately, not scored.
TOOLING_PATH = re.compile(r"(^|/)(migrations?|alembic|scripts?|tools?|bin|manage\.py$|setup\.py$|noxfile\.py$|fabfile\.py$)", re.I)
SIGNATURE_LINE = re.compile(r"\s*(export\s+)?(async\s+)?(def|func|fn|function|fun|public|private|protected|static)\b")
TYPE_HINT = re.compile(r"(:\s*|->\s*)[A-Z]\w*(\[[^\]]*\])?")
IMPORT_LINE = re.compile(r"\s*(from\s+\S+\s+)?import\b|\s*(use|using|require)\b")


def sentences(text: str, limit: int = 3, pattern: re.Pattern | None = None) -> list[str]:
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text or "") if part.strip()]
    if pattern is not None:
        matched = [part for part in parts if pattern.search(part)]
        parts = matched or parts
    return [part if len(part) <= 320 else part[:319] + "…" for part in parts[:limit]]


def target_matcher(ctx: dict, target_id: str) -> tuple[dict, re.Pattern | None, str]:
    """Node for the target, a regex over raw source/annotations, and a human label."""
    node = ctx["nodes"].get(target_id)
    if node is None:
        raise KeyError(target_id)
    if node["type"] == "resource":
        spec = RESOURCE_BY_ID[node["resource"]]
        return node, re.compile(spec.mention, re.I) if spec.mention != r"(?!)" else None, spec.label
    if node["type"] == "table":
        name = re.escape(node["label"])
        return node, re.compile(rf"(?<![\w.]){name}(?!\w)", re.I), f"table {node['label']}"
    short = node["qualname"].split(".<locals>.")[-1].split(".")[-1]
    return node, re.compile(rf"(?<![\w$]){re.escape(short)}\s*\(", re.I), node["qualname"]


def direct_dependents(ctx: dict, target_id: str, node: dict, pattern: re.Pattern | None) -> dict[str, dict]:
    """uid -> how it references the target (graph edge, annotation text, raw source lines)."""
    units, edges = ctx["unit_by_id"], ctx["edges"]
    found: dict[str, dict] = {}

    def note(uid: str, source: str, detail: str, line: int | None = None) -> None:
        entry = found.setdefault(uid, {"sources": [], "lines": [], "details": []})
        if source not in entry["sources"]:
            entry["sources"].append(source)
        if line and line not in entry["lines"]:
            entry["lines"].append(line)
        if detail and detail not in entry["details"]:
            entry["details"].append(detail)

    targets = {target_id}
    if node["type"] == "resource":  # a datastore outage also breaks every table stored in it
        # `PostgreSQL` from config and `PostgreSQL (via ORM)` from code are the same server.
        targets |= {n["id"] for n in ctx["nodes"].values()
                    if n["type"] == "resource" and n.get("engine") == node["resource"]}
        if node.get("engine") and f"res:{node['engine']}" in ctx["nodes"]:
            targets.add(f"res:{node['engine']}")
        stores = {ctx["nodes"][t]["resource"] for t in targets}
        targets |= {n["id"] for n in ctx["nodes"].values() if n["type"] == "table" and stores & set(n.get("stores", []))}
    for edge in edges:
        if edge["target"] in targets and edge["source"] in units and edge["kind"] != "calls":
            # Holding a client (`cache: Redis` parameter, a name) is not using it: only real calls,
            # SQL, string/doc references or an annotation claim make a function a direct dependent.
            kinds = set(edge.get("evidence") or [])
            if edge["kind"] == "uses" and kinds and not kinds & {"call", "sql", "string", "doc", "orm"} \
                    and edge["provenance"] != "confirmed":
                continue
            label = "uses" if edge["target"] == target_id else f"uses {ctx['nodes'][edge['target']]['label']}"
            for line in edge.get("lines", [])[:3]:
                note(edge["source"], "graph", label, line)
            if not edge.get("lines"):
                note(edge["source"], "graph" if edge["provenance"] != "annotation" else "annotation", label)
        if node["type"] == "function" and edge["kind"] == "calls" and edge["target"] == target_id:
            for line in edge.get("lines", [])[:3]:
                note(edge["source"], "graph", "calls it", line)
    if pattern is None:
        return found
    for uid, unit in units.items():
        if uid == target_id:
            continue
        if is_section(unit) and unit.get("language") not in CODE_LANGUAGES:
            continue  # docs/config: their own graph edges (above) already say what they name
        mentions = text_mentions(unit["architecture_text"]) if node["type"] == "resource" else {}
        if node["type"] == "resource" and mentions.get(node["resource"]) == "positive":
            note(uid, "architecture_text", "named in its Connections annotation")
        elif node["type"] == "table" and table_mentioned(unit["architecture_text"] or "", node["label"]):
            note(uid, "architecture_text", "named in its Connections annotation")
        elif node["type"] == "function" and pattern.search(unit["architecture_text"] or "") \
                and not re.search(r"\b(no|not|without)\b[^.]{0,40}" + pattern.pattern, unit["architecture_text"], re.I):
            note(uid, "architecture_text", "named in its Connections annotation")
        # Raw source: comments/docstrings excluded so a mention in prose is not a dependency. Signature
        # lines, type hints and imports are excluded too: passing a `cache: Redis` client through is not
        # using it; the callee that calls Redis is the direct dependent and this caller is reached via it.
        if node["type"] == "table" and ctx.get("model_tables"):
            continue  # ORM projects: table use is resolved through the model classes (graph edges), not the bare word
        if node["type"] == "resource" and node["resource"] in GRAPH_ONLY_RESOURCES:
            # Generic words ("database", "session", "sqlalchemy") in code are not usage: the graph's
            # ORM/call evidence above is authoritative for these.
            continue
        for offset, line in enumerate(unit["source_code"].splitlines()):
            code = re.sub(r"(#|//).*$", "", line)
            if re.match(r"\s*(\"\"\"|'''|\*|/\*|@)", line) or SIGNATURE_LINE.match(line):
                continue
            code = TYPE_HINT.sub("", code)
            if IMPORT_LINE.match(code):
                continue
            if pattern.search(code):
                note(uid, "raw_code", "referenced in code", unit["start_line"] + offset)
                if len(found[uid]["lines"]) >= 6:
                    break
    return found


def table_mentioned(text: str, table: str) -> bool:
    """`payments table`, `the payments ledger`, `FROM payments`: yes. `payments APIs`: no."""
    name = re.escape(table)
    return bool(re.search(
        rf"(?<![\w.])(?:{name}\s+(?:table|ledger|rows?|records?)|(?:table|tables)\s+(?:named\s+)?[`'\"]?{name}\b"
        rf"|(?:from|into|update|join)\s+[`'\"]?{name}\b|[`'\"]{name}[`'\"]\s+table|\b{name}\s+and\s+\w+\s+tables)",
        text, re.I))


def handler_for(xray: dict, call_lines: list[int], resource: str | None) -> dict | None:
    """The handler that guards one of the given call lines (or matches the resource)."""
    guards = set()
    for call in xray.get("calls", []):
        # Statement lines and call lines can differ by a line or two for multi-line calls
        # (`send_email_task.delay(\n ...)`): match the call that starts on, or spans, the line.
        if call["line"] in call_lines or any(0 <= line - call["line"] <= 2 for line in call_lines) \
                or (resource and resource in call.get("resources", [])):
            guards.update(call.get("guarded_by", []))
    for handler in xray.get("handlers", []):
        if handler["line"] in guards:
            return handler
    return None


NETWORK_RESOURCES = {"http", "payment_gateway", "inventory_api", "sms_gateway", "carrier_api", "geocoding_api",
                     "s3", "smtp", "elasticsearch", "redis", "postgresql", "mongodb", "kafka", "sqlite", "sql", "celery"}


def is_section(unit: dict) -> bool:
    return " \u00a7 " in unit["qualname"]


def outcome_for(xray: dict | None, lines: list[int], resource: str | None, scenario: str,
                unit: dict | None = None, upstream_status: int | None = None) -> dict:
    """Does this function contain the failure or let it propagate? Evidence from its own code."""
    if unit is not None and is_section(unit):
        kind = "documentation" if unit.get("language") in {"markdown", "rst", "text", "html"} else "configuration"
        return {"verdict": "reference", "line": unit["start_line"],
                "text": f"{kind.capitalize()} that names it; review/update it (no code runs here)."}
    if unit is not None and TOOLING_PATH.search(unit["file_path"]):
        return {"verdict": "reference", "line": unit["start_line"],
                "text": "Migration/tooling code, not on a request path; check it if you change or move this."}
    if xray is None:
        return {"verdict": "unknown", "text": "Could not be statically analysed.", "line": None}
    if scenario in {"schema_change", "bad_data"}:
        # Exceptions handlers rarely protect against wrong shapes/values: wrong data flows on.
        validates = [guard for guard in xray.get("guards", []) if not lines or abs(guard["line"] - min(lines)) <= 6]
        if validates:
            return {"verdict": "partial", "line": validates[0]["line"],
                    "text": f"has a check near the use (`{validates[0]['text'][:80]}`); it may reject bad values, "
                            "but code that reads renamed/missing fields will still break."}
        return {"verdict": "propagates", "line": lines[0] if lines else None,
                "text": "uses the data without visible validation; wrong values flow to callers or users."}
    handler = handler_for(xray, lines, resource)
    if handler is None:
        relevant = [call for call in xray.get("calls", []) if call["line"] in lines]
        timeout = any(call.get("has_timeout") for call in relevant)
        network = any(set(call.get("resources", [])) & NETWORK_RESOURCES for call in relevant) or (
            resource in NETWORK_RESOURCES)
        text = "has no exception handler around the call, so the error propagates to its caller"
        if upstream_status:
            text = f"does not catch it, so the HTTP {upstream_status} from below propagates to its caller"
        if scenario == "latency":
            if timeout:
                text = "sets a timeout, so it fails fast instead of hanging; the timeout error then propagates"
            elif network:
                text = "has no timeout on the call, so requests can hang until an upstream timeout"
            else:
                text = "waits on the slow call; the delay adds to every request through here"
        return {"verdict": "propagates", "text": text + ".", "line": lines[0] if lines else None,
                "timeout": timeout, "status": upstream_status}
    action = handler["action"]
    catches = ", ".join(handler["catches"])
    if action == "converts":
        return {"verdict": "converts", "line": handler["line"], "status": _status(handler["detail"]),
                "text": f"catches {catches} and converts it to {handler['detail']}; callers see that error instead."}
    if action in {"reraises", "cleanup_reraise"}:
        return {"verdict": "propagates", "line": handler["line"],
                "text": f"catches {catches}, {handler['detail']}; the error still propagates.", "status": upstream_status}
    if action in CONTAINS_ACTIONS:
        return {"verdict": "contained", "line": handler["line"],
                "text": f"catches {catches} and {handler['detail']}: the failure stops here (degraded behavior, not a crash)."}
    return {"verdict": "propagates", "line": handler["line"], "text": f"handles {catches}.", "status": upstream_status}


def _status(text: str) -> int | None:
    match = re.search(r"\b([45]\d\d)\b", text or "")
    return int(match.group(1)) if match else None


def critical_tags(unit: dict) -> list[str]:
    haystack = " ".join([unit["qualname"], unit["file_path"], unit.get("behavior_text") or ""])
    return [label for label, pattern in CRITICAL_PATHS if pattern.search(haystack)]


def score(direct: int, indirect: int, total: int, entries: int, unhandled: int, contained: int,
          critical: set[str], safeguards: int, scenario: str, hanging: int = 0) -> tuple[int, list[dict]]:
    """0-100 heuristic. Every factor is returned so the number is explainable, not magic."""
    factors = []

    def add(points: float, label: str) -> None:
        if points:
            factors.append({"points": round(points), "label": label})

    affected = direct + indirect
    share = affected / total if total else 0
    add(min(30, share * 90), f"{affected} of {total} functions affected ({round(share * 100)}%)")
    add(min(25, entries * 6), f"{entries} user-facing entry point{'s' if entries != 1 else ''} reachable")
    add(min(20, unhandled * 2.5), f"{unhandled} place{'s' if unhandled != 1 else ''} where the error is not handled")
    add(min(15, 5 * len(critical)), "critical paths: " + ", ".join(sorted(critical)) if critical else "")
    add(min(10, indirect * 1.5), f"cascades {indirect} call{'s' if indirect != 1 else ''} beyond the direct users")
    if scenario in {"schema_change", "bad_data"}:
        add(8, "data problems are not caught by exception handlers")
    if scenario == "latency" and hanging:
        add(min(12, hanging * 3), f"{hanging} network call{'s' if hanging != 1 else ''} without a timeout can hang requests")
    add(-min(15, contained * 4), f"{contained} function{'s' if contained != 1 else ''} degrade gracefully (fallback / swallow)")
    add(-min(10, safeguards * 3), f"{safeguards} safeguard{'s' if safeguards != 1 else ''} (idempotency, locks, retries)")
    raw = sum(item["points"] for item in factors)
    weight = SCENARIO_WEIGHT.get(scenario, 1.0)
    if weight != 1.0 and raw > 0:
        factors.append({"points": round(raw * weight) - raw,
                        "label": f"{SCENARIOS[scenario]['label']} is scored at {round(weight * 100)}% of a full outage"})
    value = max(0, min(100, round(sum(item["points"] for item in factors))))
    return value, sorted(factors, key=lambda item: -abs(item["points"]))


def level(value: int) -> str:
    # Three coarse bands on purpose: the weights are not calibrated against real incidents.
    return "high" if value >= 50 else "medium" if value >= 25 else "low"


DYNAMIC_DISPATCH = re.compile(
    r"\bgetattr\(|\bglobals\(\)\[|\bimportlib\b|__import__\(|\beval\(|\bexec\(|\bHANDLERS\[|\bhandlers\[|\bregistry\["
    r"|\.invoke\(|\breflect\.|Class\.forName|Method\.invoke|\bsend\(:|\bpublic_send\b|\bcall_user_func|\$\w+\(\)|\[\w+\]\(")
FRAMEWORK = re.compile(r"\b(fastapi|flask|django|starlette|express|koa|nestjs|@nestjs|springframework|gin-gonic|echo|"
                       r"fiber|actix|axum|rails|laravel|aspnetcore|Microsoft\.AspNetCore|celery)\b", re.I)


def blind_spots(ctx: dict, node: dict, target_id: str, code_items: dict[str, dict], chains: list[dict],
                max_depth: int, truncated: bool, references: list[dict] | None = None) -> list[dict]:
    """What this static analysis cannot see, so 'low' is never mistaken for 'safe'."""
    units = ctx["unit_by_id"]
    references = references or []
    spots: list[dict] = []

    def ref(uid: str) -> dict:
        unit = units[uid]
        return {"id": uid, "qualname": unit["qualname"], "file": unit["file_path"], "line": unit["start_line"]}

    def add(kind: str, severity: str, text: str, items: list[str] | None = None) -> None:
        spots.append({"kind": kind, "severity": severity, "text": text, "items": [ref(uid) for uid in (items or [])][:12]})

    if node["type"] == "function" and not ctx["calls_in"].get(target_id) and not node.get("entry_points") \
            and not code_items:
        add("no_callers", "high",
            f"Nothing in the index calls {node['qualname']} and it is not a recognised entry point. It may be called "
            "by a framework, a scheduler, a message consumer, dynamic dispatch or another service. "
            "The impact is unknown, not low.", [target_id])
    # The strongest warning sign: docs/config/dependencies say the project uses this target, but no code
    # was found that does. The code reaches it through something not recognised (ORM, wrapper, plugin).
    if node["type"] in {"resource", "table"} and not code_items and references:
        add("unseen_usage", "high",
            f"Docs or config mention {node['label']} ({len(references)} place{'s' if len(references) != 1 else ''}), "
            "but no code that uses it was recognised. The code probably reaches it through a library or wrapper "
            "this analysis does not know. The impact is unknown, not low.", [ref_["id"] for ref_ in references])
    elif node["type"] == "resource" and not code_items:
        add("no_code_usage", "warn",
            f"No code that uses {node['label']} was recognised. If the project does use it, it is through a library "
            "or wrapper this analysis does not know.")
    # A chain "ends at a caller" either because the function truly has no visible callers (a blind
    # spot) or because its callers were already reached by another chain (fully visible, fine).
    dead_ends = sorted({chain["steps"][-1]["id"] for chain in chains
                        if chain["ends"] == "caller" and not ctx["calls_in"].get(chain["steps"][-1]["id"])})
    if dead_ends:
        add("dead_ends", "warn",
            f"{len(dead_ends)} chain{'s' if len(dead_ends) != 1 else ''} stop at functions with no visible callers and no "
            "recognised entry point. Whatever calls them (framework, job, other repo) is not shown, so the real "
            "reach may be wider.", dead_ends)
    annotation_only = [uid for uid, item in code_items.items() if item["depth"] == 1
                       and set((item.get("reference") or {}).get("sources", [])) <= {"architecture_text", "annotation"}]
    if annotation_only:
        add("annotation_only", "warn",
            f"{len(annotation_only)} match{'es' if len(annotation_only) != 1 else ''} come only from the AI-written "
            "Connections annotation; the code does not show the dependency. Verify before acting on them.", annotation_only)
    dynamic = [uid for uid in {*code_items, *([target_id] if node["type"] == "function" else [])}
               if DYNAMIC_DISPATCH.search(units[uid]["source_code"])]
    if dynamic:
        add("dynamic_dispatch", "warn",
            f"{len(dynamic)} function{'s' if len(dynamic) != 1 else ''} on the chain use dynamic dispatch (registries, "
            "getattr, reflection). Calls made that way are not followed.", sorted(dynamic))
    lighter = [uid for uid, item in code_items.items() if item["language"] != "python"]
    if lighter:
        languages = sorted({code_items[uid]["language"] for uid in lighter})
        add("lighter_analysis", "info",
            f"{len(lighter)} affected function{'s' if len(lighter) != 1 else ''} are in {', '.join(languages)}; "
            "error handling and call resolution there are less precise than for Python.", lighter)
    unanalysed = [uid for uid in code_items if ctx["xrays"].get(uid) is None]
    if unanalysed:
        add("unanalysed", "warn", f"{len(unanalysed)} function{'s' if len(unanalysed) != 1 else ''} could not be "
            "statically analysed; their handling is unknown.", unanalysed)
    propagating_entries = [uid for uid, item in code_items.items()
                           if item["entry_points"] and item["outcome"]["verdict"] == "propagates"]
    if propagating_entries:
        framework = any(FRAMEWORK.search(units[uid]["context_text"] + units[uid]["source_code"]) for uid in propagating_entries)
        add("framework_handlers", "info",
            "'Unhandled' means not caught in the function itself. "
            + ("A framework-level error handler or middleware may still turn these into a 500 or a friendlier response."
               if framework else "A global error handler outside the index may still catch these."), propagating_entries)
    hit_limit = [uid for uid, item in code_items.items() if item["depth"] >= max_depth and ctx["calls_in"].get(uid)]
    if hit_limit or truncated:
        add("depth_limit", "warn",
            f"The traversal stopped at {max_depth} hops{' or ' + str(MAX_AFFECTED) + ' functions' if truncated else ''}; "
            "callers beyond that are not included.", hit_limit)
    if node["type"] == "resource" and node.get("resource") in {"http", "sql"}:
        add("generic_target", "info",
            f"'{node['label']}' is a generic category: several different services may be grouped under it.")
    return spots


def confidence_of(spots: list[dict], code_items: dict[str, dict]) -> dict:
    """How much to trust the picture. Documented rules, not a statistic."""
    kinds = {spot["kind"] for spot in spots}
    reasons = []
    if "unseen_usage" in kinds:
        return {"level": "low", "reason": "Docs/config say it is used, but no code using it was recognised."}
    if "no_code_usage" in kinds:
        return {"level": "low", "reason": "No code using it was recognised, so absence of impact is not proven."}
    if "no_callers" in kinds:
        return {"level": "low", "reason": "No callers are visible, so the real impact cannot be estimated."}
    if "depth_limit" in kinds:
        reasons.append("the traversal was cut off")
    share_annotation = (sum(1 for spot in spots if spot["kind"] == "annotation_only" for _ in spot["items"])
                        / max(1, sum(1 for item in code_items.values() if item["depth"] == 1)))
    if share_annotation > 0.3:
        reasons.append("many matches rely only on AI annotations")
    if "dynamic_dispatch" in kinds:
        reasons.append("dynamic dispatch is used on the chain")
    if len(reasons) >= 2:
        return {"level": "low", "reason": "; ".join(reasons).capitalize() + "."}
    if reasons or kinds & {"dead_ends", "lighter_analysis", "unanalysed", "annotation_only"}:
        detail = reasons[0] if reasons else (
            "some chains stop at functions with no visible callers" if "dead_ends" in kinds
            else "part of the chain is analysed less precisely")
        return {"level": "medium", "reason": detail[:1].upper() + detail[1:] + "."}
    return {"level": "high", "reason": "Every step is backed by code evidence and the call chain is fully visible."}


def enqueue_only(ctx: dict, uid: str, via: str) -> bool:
    """Every call from uid to via is `.delay()` / `.apply_async()` / `.send()`: an enqueue, not a run."""
    calls = [edge for edge in ctx["edges"] if edge["kind"] == "calls" and edge["source"] == uid and edge["target"] == via]
    return bool(calls) and all("enqueue" in (edge.get("evidence") or []) for edge in calls)


def call_kinds(ctx: dict, uid: str, via: str) -> set[str]:
    """How uid reaches via: call / enqueue / scheduled / injected / injected_unused."""
    return {kind for edge in ctx["edges"] if edge["kind"] == "calls" and edge["source"] == uid and edge["target"] == via
            for kind in (edge.get("evidence") or ["call"])}


def retry_policy(ctx: dict, uid: str) -> dict | None:
    """The task's retry decorator (Celery `autoretry_for=...`, `max_retries=...`, tenacity `@retry`), if any."""
    for item in (ctx["xrays"].get(uid) or {}).get("retries", []):
        if item.get("text", "").startswith("retry decorator"):
            return item
    return None


def earlier_writes(ctx: dict, uid: str, call_lines: list[int], failing: str | None = None) -> list[str]:
    """Tables this function writes BEFORE the failing call (on a different store): a partial write."""
    if not call_lines:
        return []
    first = min(call_lines)
    nodes = ctx["nodes"]
    found = []
    for edge in ctx["edges"]:
        if edge["source"] != uid or edge["kind"] != "sql" or not edge.get("lines"):
            continue
        table = nodes.get(edge["target"], {})
        if failing and failing in table.get("stores", []):
            continue  # the same store is down: those writes fail too
        if set(edge.get("ops") or []) & {"INSERT", "UPDATE", "DELETE", "UPSERT"} and min(edge["lines"]) < first:
            found.append(table.get("label", edge["target"]))
    return sorted(set(found))


def simulate(ctx: dict, target_id: str, scenario: str = "outage", max_depth: int = MAX_DEPTH) -> dict:
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown scenario '{scenario}'.")
    node, pattern, label = target_matcher(ctx, target_id)
    units, xrays, nodes = ctx["unit_by_id"], ctx["xrays"], ctx["nodes"]
    info = SCENARIOS[scenario]
    resource = node.get("resource") if node["type"] == "resource" else None
    direct = direct_dependents(ctx, target_id, node, pattern)
    resource_targets = {target_id}
    if node["type"] == "resource" and node.get("same_as"):
        resource_targets.add(node["same_as"])
    direct.pop(target_id, None)
    if node["type"] == "function":
        # The changed function is hop 0: its own behavior is the trigger.
        direct = {uid: data for uid, data in direct.items() if uid != target_id}

    affected: dict[str, dict] = {}
    # (uid, depth, via, call lines, HTTP status from below, or "background" when the hop below only schedules work)
    queue: deque[tuple[str, int, str | None, list[int], int | str | None]] = deque()
    for uid, data in sorted(direct.items(), key=lambda item: (units[item[0]]["file_path"], units[item[0]]["start_line"])):
        queue.append((uid, 1, None, data["lines"], None))
    if node["type"] == "function":
        # The changed/failing function itself is hop 0 of every chain.
        for caller in sorted(ctx["calls_in"].get(target_id, ())):
            if caller not in direct:
                queue.append((caller, 1, None, [edge["lines"][0] for edge in ctx["edges"] if edge["kind"] == "calls"
                                                and edge["source"] == caller and edge["target"] == target_id
                                                and edge.get("lines")], None))
                direct[caller] = {"sources": ["call graph"], "lines": [], "details": ["calls it"]}
    while queue and len(affected) < MAX_AFFECTED:
        uid, depth, via, lines, upstream_status = queue.popleft()
        if uid in affected:
            continue
        unit, xray = units[uid], xrays.get(uid)
        call_lines = lines
        if via is not None:  # find the line where it calls the failing function
            call_lines = [edge["lines"][0] for edge in ctx["edges"]
                          if edge["kind"] == "calls" and edge["source"] == uid and edge["target"] == via and edge.get("lines")]
        after_response = upstream_status == "background"  # marker set when the previous hop only schedules work
        if after_response:
            upstream_status = None
        outcome = outcome_for(xray, call_lines, resource if via is None else None, scenario, unit, upstream_status)
        # How this function reaches the failing one: through the previous hop, or (hop 1 of a function
        # target) directly.
        callee = via if via is not None else (target_id if node["type"] == "function" else None)
        kinds = call_kinds(ctx, uid, callee) if callee is not None else set()
        direct_kinds = set()
        if via is None and resource:
            direct_kinds = {kind for edge in ctx["edges"] if edge["source"] == uid and edge["kind"] == "uses"
                            and edge["target"] in resource_targets for kind in edge.get("evidence") or []}
        if callee is not None and scenario in {"outage", "latency"} and enqueue_only(ctx, uid, callee):
            # `task.delay(...)` only enqueues: the task fails later in the worker, this caller already returned.
            policy = retry_policy(ctx, callee)
            retry_text = (f"The task retries automatically ({', '.join(f'{k}={v}' for k, v in policy['policy'].items())}), "
                          "so a short outage may recover; a long one exhausts the retries and the job is lost."
                          if policy and policy.get("automatic") else
                          "The task has a retry setting but no automatic retry on errors; check it."
                          if policy else "No retry policy is visible on the task, so the job is lost.")
            outcome = {"verdict": "deferred", "line": call_lines[0] if call_lines else None,
                       "retry": policy.get("policy") if policy else None,
                       "text": "only enqueues it as a background job, so it returns success; the failure happens "
                               f"later in the worker and the user is not told. {retry_text}"}
        elif scenario in {"outage", "latency"} and ((callee is not None and kinds == {"scheduled"})
                                                     or "scheduled" in direct_kinds or after_response):
            # FastAPI/Starlette BackgroundTasks, asyncio.create_task, executors: the work runs after the
            # response is sent, so the request itself succeeds and nobody sees the error. Callers of a function
            # that only schedules the work (route → helper → add_task) are in the same position.
            outcome = {"verdict": "background", "line": call_lines[0] if call_lines else (lines[0] if lines else None),
                       "text": ("calls a helper that only schedules the work as a background task, so it still "
                                "succeeds; the failure happens after the response and the user is not told."
                                if after_response else
                                "hands the work to a background task that runs after the response is sent, so the "
                                "request still succeeds; the failure happens afterwards and the user is not told.")}
        elif callee is not None and kinds == {"injected_unused"}:
            # `current_user = Depends(auth)` used only as a gate: the framework still runs it on every request, so
            # an error there still fails this handler; but wrong VALUES never reach this code.
            if scenario in {"schema_change", "bad_data"}:
                outcome = {"verdict": "gate", "line": call_lines[0] if call_lines else None,
                           "text": "uses it only as an injected gate (`Depends`) and never reads the value: it breaks "
                                   "if the dependency raises, but changed fields do not reach this code."}
            elif outcome["verdict"] in {"propagates", "converts"}:
                outcome = {**outcome, "text": "declares it as an injected dependency (`Depends`) without using the "
                                              "value; the framework still resolves it on every request, so "
                                              + outcome["text"]}
        elif outcome["verdict"] in {"propagates", "converts"} and scenario == "outage":
            earlier = earlier_writes(ctx, uid, call_lines, resource)
            if earlier:
                outcome = {**outcome, "partial_write": earlier,
                           "text": outcome["text"] + f" Writes earlier in this function ({', '.join(earlier)}) "
                                   "are already done, with no rollback visible: a partial write."}
        entry_points = [item["label"] for item in nodes[uid].get("entry_points", [])]
        errors_pattern = re.compile("|".join(filter(None, [pattern.pattern if pattern else "", r"\b[45]\d\d\b", r"fail|error|timeout|unavailable|raise|except"])), re.I)
        affected[uid] = {
            "id": uid, "qualname": unit["qualname"], "file": unit["file_path"], "line": unit["start_line"],
            "language": unit.get("language") or "python", "depth": depth,
            "via": units[via]["qualname"] if via else label, "via_id": via,
            "reference": direct.get(uid) if via is None else {"sources": ["call graph"], "lines": call_lines, "details": ["calls it"]},
            "outcome": outcome, "entry_points": entry_points, "critical": critical_tags(unit),
            "errors": sentences(unit["errors_text"], 3, errors_pattern),
            "behavior": sentences(unit.get("behavior_text") or "", 2),
            "raises": sorted({item["status"] for item in (xray or {}).get("raises", []) if item.get("status")}),
            "safeguards": safeguards_in(unit),
        }
        if outcome["verdict"] in {"contained", "reference", "deferred"} or depth >= max_depth:
            continue
        if outcome["verdict"] == "background":
            # Keep walking so the entry point that triggered the scheduling is listed, marked background too.
            for caller in sorted(ctx["calls_in"].get(uid, ())):
                if caller not in affected and caller != target_id:
                    queue.append((caller, depth + 1, uid, [], "background"))
            continue
        passed = outcome.get("status") if outcome["verdict"] in {"converts", "propagates"} else None
        for caller in sorted(ctx["calls_in"].get(uid, ())):
            if caller not in affected and caller != target_id:
                queue.append((caller, depth + 1, uid, [], passed))

    total = len(units)
    code_items = {uid: item for uid, item in affected.items() if item["outcome"]["verdict"] != "reference"}
    references = [item for item in affected.values() if item["outcome"]["verdict"] == "reference"]
    direct_ids = [uid for uid, item in code_items.items() if item["depth"] == 1]
    indirect_ids = [uid for uid, item in code_items.items() if item["depth"] > 1]
    unhandled = sum(item["outcome"]["verdict"] in {"propagates", "unknown"}
                    and not (scenario == "latency" and "waits on the slow call" in item["outcome"]["text"])
                    for item in code_items.values())
    contained = sum(item["outcome"]["verdict"] == "contained" for item in affected.values())
    deferred = sum(item["outcome"]["verdict"] in {"deferred", "background"} for item in code_items.values())
    entries = sorted({(ep, item["qualname"], item["id"]) for item in code_items.values() for ep in item["entry_points"]})
    if node["type"] == "function":
        # A failing endpoint is itself user facing even when nothing calls it.
        entries = sorted(set(entries) | {(ep["label"], node["qualname"], target_id) for ep in node.get("entry_points", [])})
    critical = {tag for item in code_items.values() for tag in item["critical"]}
    if node["type"] == "function":
        critical |= set(critical_tags(units[target_id]))
    safeguard_count = sum(len(item["safeguards"]) for item in code_items.values())
    hanging = sum(1 for item in code_items.values() if "no timeout on the call" in item["outcome"]["text"])
    risk, factors = score(len(direct_ids), len(indirect_ids), total, len(entries), unhandled, contained,
                          critical, safeguard_count, scenario, hanging)
    if node["type"] == "function" and not code_items:
        own = xrays.get(target_id) or {}
        statuses = sorted({item["status"] for item in own.get("raises", []) if item.get("status")})
        if entries:
            # A failing endpoint hurts its own users even with no callers in the index.
            factors.insert(0, {"points": min(25, 10 * len(entries)),
                               "label": f"it is itself an entry point ({', '.join(ep for ep, _, _ in entries)})"})
            risk = max(0, min(100, risk + min(25, 10 * len(entries))))
        if statuses:
            factors.append({"points": 0, "label": "its own error responses: " + ", ".join(f"HTTP {s}" for s in statuses)})
    chains = cascade_chains(affected, label)
    spots = blind_spots(ctx, node, target_id, code_items, chains, max_depth, len(affected) >= MAX_AFFECTED, references)
    confidence = confidence_of(spots, code_items)
    rating = level(risk)
    if any(spot["kind"] in {"no_callers", "unseen_usage"} for spot in spots):
        rating = "unknown"  # never present an unseen caller set or unrecognised usage as 'low impact'
    surfaced = sorted({item["outcome"]["status"] for item in code_items.values() if item["outcome"].get("status")})
    user_impact = impact_lines(code_items, entries, info, label, node["type"], scenario)
    if rating == "unknown" and node["type"] == "function":
        user_impact = [f"Unknown: no callers of {label} are visible in the index, so who is affected cannot be traced. "
                       "Search for where it is registered or invoked (routes, jobs, consumers, other services)."]
    elif rating == "unknown":
        user_impact = [f"Unknown: the project's docs/config say it uses {label}, but no code that uses it was "
                       "recognised, so the affected functions cannot be listed. Search the code for its client library."]
    return {
        "target": {"id": target_id, "type": node["type"], "label": label,
                   "kind": node.get("kind") or node["type"], "file": node.get("file"), "line": node.get("start_line")},
        "scenario": {"id": scenario, "label": info["label"],
                     "description": f"{label} {info['verb']}: {info[node['type'] if node['type'] in info else 'function']}."},
        # `heuristic_score` is the uncalibrated sum behind `level`; the dashboard shows only the level.
        "risk": {"level": rating, "heuristic_score": risk, "factors": factors, "confidence": confidence},
        "blind_spots": spots,
        "counts": {"direct": len(direct_ids), "indirect": len(indirect_ids), "total_functions": total,
                   "references": len(references),
                   "entry_points": len(entries), "unhandled": unhandled, "contained": contained, "deferred": deferred,
                   "converted": sum(item["outcome"]["verdict"] == "converts" for item in code_items.values())},
        "entry_points": [{"label": ep, "qualname": qualname, "id": uid} for ep, qualname, uid in entries][:30],
        "surfaced_statuses": [status for status in surfaced if status],
        "critical_paths": sorted(critical),
        "chains": chains[:12],
        "affected": sorted(code_items.values(), key=lambda item: (item["depth"], item["file"], item["line"])),
        "user_impact": user_impact,
        "recommendations": recommendations(code_items, node, scenario, label),
        "references": [{"id": item["id"], "qualname": item["qualname"], "file": item["file"], "line": item["line"],
                        "language": item["language"], "text": item["outcome"]["text"],
                        "excerpt": item["behavior"][:1]} for item in references],
        "method": ("Static traversal of the indexed snapshot: architecture annotations + raw source + resolved "
                   "calls, then each function's stored errors/behavior annotations. Nothing is executed. The impact "
                   "level comes from uncalibrated heuristic factors; read the chains and blind spots, not just the level."),
    }


def safeguards_in(unit: dict) -> list[str]:
    source = unit["source_code"]
    found = []
    if re.search(r"idempotenc", source, re.I):
        found.append("idempotency key")
    if re.search(r"FOR UPDATE|pg_advisory|\.lock\(|Lock\(\)|mutex", source, re.I):
        found.append("locking")
    if re.search(r"\bretr(y|ies)\b|backoff|autoretry", source, re.I):
        found.append("retries")
    if re.search(r"fail(s|ing)? open|fallback|degrad", source + (unit.get("behavior_text") or ""), re.I):
        found.append("graceful fallback")
    return found


def cascade_chains(affected: dict[str, dict], label: str) -> list[dict]:
    """Root-to-leaf paths: target → direct user → caller → ... → entry point / containment."""
    children: dict[str | None, list[str]] = {}
    for uid, item in affected.items():
        children.setdefault(item["via_id"], []).append(uid)
    chains = []

    def walk(uid: str, path: list[str]) -> None:
        path = [*path, uid]
        nexts = [child for child in children.get(uid, []) if child not in path]
        item = affected[uid]
        if item["outcome"]["verdict"] == "reference":
            return  # docs/config are listed separately, not as error chains
        if not nexts or item["outcome"]["verdict"] in {"contained", "deferred", "background"}:
            steps = [{"id": step, "qualname": affected[step]["qualname"], "file": affected[step]["file"],
                      "line": affected[step]["line"], "verdict": affected[step]["outcome"]["verdict"],
                      "text": affected[step]["outcome"]["text"], "entry_points": affected[step]["entry_points"],
                      "status": affected[step]["outcome"].get("status")} for step in path]
            end = steps[-1]
            chains.append({
                "from": label, "steps": steps, "length": len(steps),
                "ends": "contained" if end["verdict"] == "contained" else "deferred" if end["verdict"] in {"deferred", "background"}
                else ("user" if end["entry_points"] else "caller"),
                "summary": " → ".join([label, *[step["qualname"].split(".<locals>.")[-1] for step in steps]]),
            })
            return
        for child in nexts:
            walk(child, path)

    for root in children.get(None, []):
        walk(root, [])
    rank = {"user": 0, "deferred": 1, "caller": 2, "contained": 3}
    return sorted(chains, key=lambda chain: (rank[chain["ends"]], -chain["length"], chain["summary"]))


def impact_lines(affected: dict[str, dict], entries: list, info: dict, label: str, kind: str,
                 scenario: str = "outage") -> list[str]:
    lines = []
    if scenario in {"schema_change", "bad_data"}:
        exposed = sorted({ep for item in affected.values() if item["outcome"]["verdict"] != "gate"
                          for ep in item["entry_points"]})
        gated = sorted({ep for item in affected.values() if item["outcome"]["verdict"] == "gate"
                        for ep in item["entry_points"]} - set(exposed))
        partial = [item["qualname"] for item in affected.values() if item["outcome"]["verdict"] == "partial"]
        if exposed:
            lines.append(f"Wrong or missing values can reach users through {', '.join(exposed[:5])}"
                         f"{f' and {len(exposed) - 5} more' if len(exposed) > 5 else ''}.")
        if gated:
            lines.append(f"Gated only: {', '.join(gated[:5])} depend on it as an auth/permission check (`Depends`) "
                         "without reading its value; they fail only if it starts raising (for example rejecting "
                         "valid users).")
        writers = [item["qualname"] for item in affected.values() if "data integrity" in item["critical"]]
        if writers:
            lines.append(f"Bad values may be persisted by {', '.join(writers[:4])}; plan a data fix-up, not just a rollback.")
        if partial:
            lines.append(f"Partial protection: {', '.join(partial[:4])} check some values before using them.")
        if kind == "table" and scenario == "schema_change":
            lines.append(f"{len(affected)} function(s) read or write it; each must be updated in the same release or made tolerant first.")
        if lines:
            return lines
    # Only statuses caused by THIS failure: a handler converting it, or one propagating from below.
    surfaced: dict[int, set[str]] = {}
    startup = sorted({item["qualname"] for item in affected.values()
                      if "App startup" in item["entry_points"] and item["outcome"]["verdict"] == "propagates"})
    if startup and scenario == "outage":
        lines.append(f"The app will not start while it is down: startup ({', '.join(startup)}) needs it and does not catch the error.")
    for item in affected.values():
        status = item["outcome"].get("status")
        if status:
            surfaced.setdefault(status, set()).update(item["entry_points"] or [item["qualname"]])
    for status in sorted(surfaced):
        targets = sorted(surfaced[status])
        lines.append(f"HTTP {status} from {', '.join(targets[:4])}{' and more' if len(targets) > 4 else ''}.")
    unhandled_entries = sorted({ep for item in affected.values()
                                if item["outcome"]["verdict"] == "propagates" and not item["outcome"].get("status")
                                for ep in item["entry_points"] if ep != "App startup"})
    if unhandled_entries:
        lines.append(f"Unhandled errors (likely HTTP 500) at {', '.join(unhandled_entries[:5])}"
                     f"{f' and {len(unhandled_entries) - 5} more' if len(unhandled_entries) > 5 else ''}.")
    silent = [item for item in affected.values() if item["outcome"]["verdict"] in {"deferred", "background"}]
    deferred = sorted({ep for item in silent for ep in item["entry_points"]}) or sorted(item["qualname"] for item in silent)
    if deferred:
        lines.append(f"Silent failure: {', '.join(deferred[:5])} still report success because the work runs later "
                     "(a queued job or a background task); it fails afterwards and nobody is told.")
    retried = sorted({ep for item in affected.values() if item["outcome"].get("retry")
                      for ep in item["entry_points"] or [item["qualname"]]})
    if retried:
        lines.append(f"Retries: the background job behind {', '.join(retried[:4])} retries automatically, so a short "
                     "outage may recover without data loss.")
    writes = sorted({f"{ep} ({', '.join(item['outcome']['partial_write'])})" for item in affected.values()
                     if item["outcome"].get("partial_write") for ep in item["entry_points"] or [item["qualname"]]})
    if writes:
        lines.append(f"Partial writes: {', '.join(writes[:4])} commit data before the failing call, so a failed request "
                     "can leave rows behind.")
    contained = [item["qualname"] for item in affected.values() if item["outcome"]["verdict"] == "contained"]
    if contained:
        lines.append(f"Degraded but working: {', '.join(contained[:5])} fall back instead of failing.")
    if not lines:
        lines.append(f"No user-facing entry point was found on the chain; impact is limited to internal callers of {label}.")
    return lines


def recommendations(affected: dict[str, dict], node: dict, scenario: str, label: str) -> list[dict]:
    out = []
    for item in affected.values():
        verdict = item["outcome"]["verdict"]
        location = {"id": item["id"], "qualname": item["qualname"], "file": item["file"], "line": item["outcome"].get("line") or item["line"]}
        if verdict == "propagates" and item["depth"] == 1 and scenario in {"outage", "latency"} and not item["outcome"].get("status"):
            text = (f"Wrap the {label} call in a handler that maps the failure to a clear status (e.g. 503) or a fallback."
                    if scenario == "outage" else f"Add an explicit timeout to the {label} call so requests fail fast.")
            if scenario == "latency" and (item["outcome"].get("timeout") or "waits on" in item["outcome"]["text"]):
                continue
            out.append({**location, "text": text})
        elif verdict == "propagates" and scenario in {"schema_change", "bad_data"} and item["depth"] == 1:
            out.append({**location, "text": "Validate the fields/values read here, and add a contract test for this dependency."})
    if node["type"] == "table" and scenario == "schema_change":
        out.append({"id": None, "qualname": label, "file": None, "line": None,
                    "text": f"Ship the change in two steps (add new column, migrate readers, then drop) so the {len(affected)} readers keep working."})
    seen, unique = set(), []
    for rec in out:
        key = (rec["qualname"], rec["text"])
        if key not in seen:
            seen.add(key)
            unique.append(rec)
    return unique[:12]


def simulation_markdown(result: dict, repository: str) -> str:
    risk = result["risk"]
    lines = [f"## Impact analysis (static): {result['scenario']['description']}",
             f"*Repository:* {repository} · *Impact:* **{risk['level']}** · *Confidence:* **{risk['confidence']['level']}** "
             f"({risk['confidence']['reason']})", ""]
    lines += ["### What users will notice", *[f"- {line}" for line in result["user_impact"]], ""]
    if result["blind_spots"]:
        lines += ["### What this analysis can't see", *[f"- {spot['text']}" for spot in result["blind_spots"]], ""]
    lines += ["### Cascading error chains"]
    for chain in result["chains"][:6]:
        lines.append(f"- {chain['summary']} ({'reaches users' if chain['ends'] == 'user' else chain['ends']})")
    lines += ["", "### Factors behind the impact level (heuristic)",
              *[f"- {'raises' if f['points'] > 0 else 'lowers' if f['points'] < 0 else 'note'}: {f['label']}" for f in risk["factors"]], ""]
    if result["recommendations"]:
        lines += ["### Recommended hardening",
                  *[f"- `{rec['qualname']}`{f' ({rec['file']}:{rec['line']})' if rec['file'] else ''}: {rec['text']}"
                    for rec in result["recommendations"]], ""]
    lines.append(f"_{result['method']}_")
    return "\n".join(lines) + "\n"
