"""Repository insights derived from one stored snapshot: graph, summary card, playbooks.

Inputs are the exact stored source/context (static AST X-ray) and the stored
architecture/errors annotations. Nothing is imported or executed, and no model call is
made, so a summary can be produced automatically after every ingestion without quota.
Edges carry provenance: ``confirmed`` (annotation and code agree), ``code`` (static code
evidence only) or ``annotation`` (named by the architecture annotation only).
"""

from __future__ import annotations

import json
import re
import threading
from collections import Counter, OrderedDict, defaultdict, deque
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path, PurePosixPath

from app.analysis import (
    RESOURCE_BY_ID,
    analyze_function,
    grounding,
    perspective_diff,
    text_mentions,
    text_table_mentions,
)
from app.db import Database
from app.languages import SPECS as LANGUAGE_SPECS
from app.models import sha256_text
from app.orm import (
    ENQUEUE_METHODS,
    ORM_OPS,
    crud_models,
    database_engine,
    injected_dependencies,
    module_instances,
    orm_table_uses,
    orm_tables,
    task_broker,
)

INSIGHTS_VERSION = "insights-v3-stored-files"
LANGUAGE_LABELS = {"python": "Python", **{spec.id: spec.label for spec in LANGUAGE_SPECS}}
CODE_LANGUAGES = {"python", *(spec.id for spec in LANGUAGE_SPECS if spec.kind == "code")}
SOURCE_FILE = ".source.json"  # Hidden snapshot metadata; never parsed or indexed.
STATUS_RE = re.compile(r"\b([1-5]\d\d)\b")
EXCEPTION_RE = re.compile(r"\b([A-Z][A-Za-z]+(?:Error|Exception|Exit|Timeout|Violation))\b")
SERVICE_KINDS = {"service", "queue", "storage"}

_CACHE: OrderedDict[str, dict] = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_SIZE = 16


class InsightsNotFound(ValueError):
    pass


def module_name(file_path: str) -> str:
    path = PurePosixPath(file_path)
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def first_sentence(text: str, limit: int = 220) -> str:
    text = " ".join((text or "").split())
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    sentence = match.group(1) if match else text
    return sentence if len(sentence) <= limit else sentence[: limit - 1] + "…"


def module_docstring(context: str) -> str:
    match = re.search(r"Module docstring: (.*?)\nModule imports:", context or "", re.S)
    return first_sentence(match.group(1)) if match else ""


def analysis_source(repository: dict):
    """Where ORM/config analysis reads from: the snapshot folder when it exists, else the stored files."""
    root = repository.get("root_path")
    if root and Path(root).is_dir():
        return root
    return repository.get("files") or {}


def snapshot_source(root_path: str, data_dir: Path, files: dict | None = None) -> dict:
    """Where this snapshot came from: local folder, browser upload or GitHub import."""
    root = Path(root_path)
    uploads = (data_dir / "uploads").resolve()
    try:
        inside_uploads = root.resolve().is_relative_to(uploads)
    except OSError:
        inside_uploads = False
    if inside_uploads:
        meta = root / SOURCE_FILE
        raw = None
        if meta.is_file():
            try:
                raw = meta.read_text(encoding="utf-8")
            except OSError:
                raw = None
        raw = raw if raw is not None else (files or {}).get(SOURCE_FILE)
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and data.get("kind") == "github":
                    return {key: data.get(key) for key in (
                        "kind", "url", "owner", "repo", "ref", "commit", "subpath", "fetched_at",
                    )}
            except ValueError:
                pass
        return {"kind": "upload", "label": "Browser upload"}
    return {"kind": "local", "label": root.name}


class Resolver:
    """Resolve call names to indexed functions (static, best effort, no type inference)."""

    def __init__(self, units: list[dict]):
        self.by_module: dict[str, dict[str, dict]] = defaultdict(dict)
        self.by_qualname: dict[str, list[dict]] = defaultdict(list)
        for unit in units:
            module = module_name(unit["file_path"])
            unit["module"] = module
            self.by_module[module].setdefault(unit["qualname"], unit)
            self.by_qualname[unit["qualname"]].append(unit)
        self.modules = set(self.by_module)

    def module_for_import(self, target: str, importer: str) -> tuple[str | None, str | None]:
        """Imported dotted target -> (indexed module, remaining symbol path)."""
        # JS/TS/Ruby relative paths: './payments', '../lib/cache.js' -> module of that file.
        if "/" in target or target.startswith("./") or target.startswith("../"):
            base = PurePosixPath(*importer.split(".")[:-1]) if "." in importer else PurePosixPath()
            joined = PurePosixPath(*[part for part in (base / target).parts])
            normal: list[str] = []
            for part in joined.parts:
                if part == "..":
                    if normal:
                        normal.pop()
                elif part != ".":
                    normal.append(part)
            stem = ".".join(normal)
            stem = re.sub(r"\.(js|mjs|cjs|jsx|ts|tsx|rb|go|php)$", "", stem)
            for candidate in (stem, f"{stem}.index"):
                if candidate in self.modules:
                    return candidate, None
            tail = target.rstrip("/").rsplit("/", 1)[-1]
            matches = [module for module in self.modules if module.endswith("." + tail) or module == tail]
            return (matches[0], None) if len(matches) == 1 else (None, None)
        if target.startswith("."):
            level = len(target) - len(target.lstrip("."))
            base = importer.split(".")[:-level] if level else importer.split(".")
            target = ".".join([*base, target.lstrip(".")]).strip(".")
        parts = target.split(".")
        for cut in range(len(parts), 0, -1):
            candidate = ".".join(parts[:cut])
            # Match the module path or any suffix of it ("app.payments" -> "payments").
            for module in self.modules:
                if module == candidate or module.endswith("." + candidate) or candidate.endswith("." + module):
                    return module, ".".join(parts[cut:]) or None
        return None, None

    def lookup(self, module: str | None, symbol: str | None) -> dict | None:
        if not module or not symbol:
            return None
        table = self.by_module.get(module, {})
        return table.get(symbol) or table.get(f"{symbol}.__init__")

    def unique_class_method(self, classes: list[str], method: str) -> dict | None:
        for cls in classes:
            matches = self.by_qualname.get(f"{cls}.{method}", [])
            if len(matches) == 1:
                return matches[0]
        return None

    def owner_context(self, unit: dict, xray: dict, name: str) -> str:
        """Module context of the module a name was imported from (to read its bindings)."""
        target = xray.get("imports", {}).get(name)
        if not target:
            return ""
        source_module, _ = self.module_for_import(target, unit["module"])
        owner = next(iter(self.by_module.get(source_module, {}).values()), None) if source_module else None
        return owner["context_text"] if owner else ""

    def resolve(self, unit: dict, xray: dict, name: str) -> dict | None:
        module = unit["module"]
        qualname = unit["qualname"]
        parts = name.replace("?.", ".").replace("::", ".").replace("->", ".").split(".")
        if parts and parts[0] in {"this", "self", "$this", "@"} and len(parts) == 2:
            parts = ["self", parts[1]]
        name = ".".join(parts)
        imports = xray["imports"]
        if unit.get("language", "python") != "python":
            # `import { charge } from './payments'` -> imports['charge'] = './payments'
            if len(parts) == 1 and parts[0] in imports:
                target_module, _ = self.module_for_import(imports[parts[0]], module)
                found = self.lookup(target_module, parts[0])
                if found:
                    return found
            if len(parts) == 2 and parts[0] in imports:  # `payments.charge()` / Go `pkg.Func()`
                target_module, _ = self.module_for_import(imports[parts[0]], module)
                if target_module:
                    return self.lookup(target_module, parts[1])
                same_package = [u for u in self.by_qualname.get(parts[1], []) if u["file_path"].rsplit("/", 1)[0].endswith(parts[0])]
                if len(same_package) == 1:
                    return same_package[0]
            if len(parts) == 1:
                local = self.lookup(module, parts[0])
                if local and local is not unit:
                    return local
                # Go/Java/...: same package (directory) without imports.
                directory = unit["file_path"].rsplit("/", 1)[0] if "/" in unit["file_path"] else ""
                siblings = [u for u in self.by_qualname.get(parts[0], [])
                            if (u["file_path"].rsplit("/", 1)[0] if "/" in u["file_path"] else "") == directory and u is not unit]
                if len(siblings) == 1 and unit.get("language") in {"go", "java", "kotlin", "csharp", "rust", "c", "cpp"}:
                    return siblings[0]
            if len(parts) == 2 and parts[0] == "self":
                owner = qualname.rsplit(".", 1)[0] if "." in qualname else ""
                return self.by_module[module].get(f"{owner}.{parts[1]}") if owner else None
            if len(parts) == 2 and parts[0] in xray.get("local_classes", {}):
                return self.unique_class_method([xray["local_classes"][parts[0]]], parts[1])
            return None
        if len(parts) == 1:
            nested = self.by_module[module].get(f"{qualname}.<locals>.{name}")
            if nested:
                return nested
            scope = qualname.split(".<locals>.")
            for depth in range(len(scope) - 1, 0, -1):
                candidate = self.by_module[module].get(".<locals>.".join(scope[:depth]) + f".<locals>.{name}")
                if candidate:
                    return candidate
            local = self.lookup(module, name)
            if local and local is not unit:
                return local
            if name in imports:
                target_module, symbol = self.module_for_import(imports[name], module)
                return self.lookup(target_module, symbol)
            return None
        root, rest = parts[0], parts[1:]
        if root in {"self", "cls"} and len(rest) == 1:
            owner = qualname.rsplit(".", 1)[0] if "." in qualname else ""
            if owner and "<locals>" not in owner:
                return self.by_module[module].get(f"{owner}.{rest[0]}")
            return None
        if root in xray["param_classes"] and len(rest) == 1:
            return self.unique_class_method(xray["param_classes"][root], rest[0])
        if root in xray.get("local_classes", {}) and len(rest) == 1:
            return self.unique_class_method([xray["local_classes"][root]], rest[0])
        # Module-level instances: `user_crud = CRUDBase(model=User)` then `user_crud.create(...)`,
        # possibly imported from another module (`from app.services.auth import userCrud`).
        if len(rest) == 1:
            cls = module_instances(unit["context_text"]).get(root)
            if cls is None and root in imports:
                cls = module_instances(self.owner_context(unit, xray, root)).get(root)
            if cls:
                found = self.unique_class_method([cls.split(".")[-1]], rest[0])
                if found:
                    return found
        # Task queues: `send_email_task.delay(...)` / `.apply_async(...)` / `.send(...)` enqueue the task.
        if len(rest) == 1 and rest[0] in ENQUEUE_METHODS:
            return self.resolve(unit, xray, root)
        if root in imports:
            target_module, symbol = self.module_for_import(imports[root], module)
            symbol = ".".join([part for part in [symbol, *rest] if part])
            return self.lookup(target_module, symbol)
        if root in self.by_module[module] and len(rest) == 1:  # Class.method in the same module
            return self.by_module[module].get(f"{root}.{rest[0]}")
        return None


def arch_quote(text: str, pattern: str) -> str | None:
    """The architecture-annotation sentence that names a dependency (shown as evidence)."""
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if re.search(pattern, sentence, re.I):
            sentence = " ".join(sentence.split())
            return sentence if len(sentence) <= 280 else sentence[:279] + "…"
    return None


def fingerprint(repository: dict, units: list[dict]) -> str:
    rows = [(str(unit["id"]), unit["source_sha256"], unit["context_sha256"],
             sha256_text(unit["architecture_text"]), sha256_text(unit["errors_text"]),
             sha256_text(unit.get("behavior_text") or "")) for unit in units]
    files = sorted((path, sha256_text(text)) for path, text in (repository.get("files") or {}).items())
    return sha256_text(json.dumps([INSIGHTS_VERSION, str(repository["id"]), repository["active_profile_id"], rows, files]))


def build_insights(repository: dict, units: list[dict], data_dir: Path) -> dict:
    """Compute graph, summary and playbooks for one snapshot (deterministic)."""
    resolver = Resolver(units)
    xrays: dict[str, dict] = {}
    failed: list[str] = []
    for unit in units:
        try:
            xrays[str(unit["id"])] = analyze_function(unit["source_code"], unit["start_line"], unit["context_text"],
                                                      unit.get("language") or "python")
        except (SyntaxError, ValueError, RecursionError):
            failed.append(f"{unit['file_path']}:{unit['qualname']}")
    known_tables = sorted({table for xray in xrays.values() for statement in xray["sql"] for table in statement["tables"]})
    # ORM models are tables too; most services never write SQL strings (see app/orm.py).
    model_tables = orm_tables(analysis_source(repository))
    known_tables = sorted(set(known_tables) | set(model_tables.values()))
    nodes: dict[str, dict] = {}
    edges: dict[tuple[str, str, str], dict] = {}
    table_stores: dict[str, set[str]] = defaultdict(set)
    calls_out: dict[str, set[str]] = defaultdict(set)
    calls_in: dict[str, set[str]] = defaultdict(set)
    unit_by_id = {str(unit["id"]): unit for unit in units}

    def edge(source: str, target: str, kind: str, provenance: str, **data) -> dict:
        key = (source, target, kind)
        current = edges.get(key)
        if current is None:
            current = edges[key] = {"source": source, "target": target, "kind": kind, "provenance": provenance,
                                    "lines": [], "ops": []}
        elif current["provenance"] != provenance:
            current["provenance"] = "confirmed" if {current["provenance"], provenance} >= {"code", "annotation"} \
                or "confirmed" in {current["provenance"], provenance} else current["provenance"]
        for line in data.get("lines", []):
            if line not in current["lines"]:
                current["lines"].append(line)
        for op in data.get("ops", []):
            if op not in current["ops"]:
                current["ops"].append(op)
        for kind_of in data.get("evidence", []):
            current.setdefault("evidence", [])
            if kind_of not in current["evidence"]:
                current["evidence"].append(kind_of)
        if data.get("flag"):
            current["flag"] = data["flag"]
        if data.get("quote") and not current.get("quote"):
            current["quote"] = data["quote"]
        return current

    for unit in units:
        uid = str(unit["id"])
        xray = xrays.get(uid)
        nodes[uid] = {
            "id": uid, "type": "function", "label": unit["qualname"].split(".<locals>.")[-1],
            "qualname": unit["qualname"], "file": unit["file_path"], "module": unit["module"],
            "language": unit.get("language") or "python", "section": " \u00a7 " in unit["qualname"],
            "start_line": unit["start_line"], "end_line": unit["end_line"],
            "complexity": xray["complexity"] if xray else None,
            "entry_points": xray["entry_points"] if xray else [],
            "is_async": xray["is_async"] if xray else False,
        }
        mentions = text_mentions(unit["architecture_text"])
        code_resources = dict(xray["resources"]) if xray else {}
        if nodes[uid]["section"] and (unit.get("language") or "python") not in CODE_LANGUAGES:
            # Docs/config: the section's own text is the evidence ("Login fails while Redis is down").
            # Annotation guesses about a document are not added on top of what it actually says.
            said = text_mentions(unit["source_code"])
            mentions = {resource: status for resource, status in said.items() if status == "positive"}
            for resource in mentions:
                code_resources[resource] = {"lines": [unit["start_line"]], "evidence": ["doc"]}
            mentions = {resource: "positive" for resource in mentions}
        specific = any(RESOURCE_BY_ID[item].kind in SERVICE_KINDS for item in code_resources)
        stores = [item for item in code_resources if RESOURCE_BY_ID[item].sql_store and item != "sql"]
        if stores:
            code_resources.pop("sql", None)
        for resource, evidence in code_resources.items():
            if resource == "http" and specific:
                continue  # The specific service node already represents this HTTP call.
            status = mentions.get(resource)
            provenance = "confirmed" if status == "positive" else "code"
            kinds = list(evidence.get("evidence", []))
            if xray and xray.get("scheduled") and resource in {r for item in xray["scheduled"] for r in item["resources"]}:
                scheduled_lines = {item["line"] for item in xray["scheduled"] if resource in item["resources"]}
                # Building a client/message object (`FastMail(conf)`, `MessageSchema(...)`) does no I/O; only a
                # method call on it (`fm.send_message(...)`) talks to the service.
                immediate = [line for line in evidence["lines"]
                             if line not in scheduled_lines and any(
                                 resource in call["resources"] and call["line"] == line
                                 and not call["name"].split(".")[-1][:1].isupper()
                                 for call in xray["calls"])]
                if not immediate:
                    kinds.append("scheduled")  # only touched by work that runs after this function returns
            edge(uid, f"res:{resource}", "uses", provenance, lines=evidence["lines"],
                 evidence=kinds,
                 flag="contradiction" if status == "negated" else None,
                 quote=arch_quote(unit["architecture_text"], RESOURCE_BY_ID[resource].mention) if status in {"positive", "negated"} else None)
        for resource, status in mentions.items():
            if status == "positive" and resource not in code_resources and resource != "sql":
                if resource == "http" and specific:
                    continue
                edge(uid, f"res:{resource}", "uses", "annotation",
                     quote=arch_quote(unit["architecture_text"], RESOURCE_BY_ID[resource].mention))
        if xray:
            for statement in xray["sql"]:
                for table in statement["tables"]:
                    edge(uid, f"table:{table}", "sql", "code", lines=[statement["line"]], ops=[statement["operation"]])
                    for store in (stores or ["sql"]):
                        table_stores[table].add(store)
            if (unit.get("language") or "python") == "python" and model_tables:
                for table, use in orm_table_uses(unit["source_code"], unit["start_line"], model_tables).items():
                    edge(uid, f"table:{table}", "sql", "code", lines=use["lines"], ops=use["ops"], evidence=["orm"])
                    table_stores[table].add("database")
                # Schema DDL at startup (`Base.metadata.create_all(bind=engine)`): needs the database to boot.
                for call in xray["calls"]:
                    if re.search(r"\bmetadata\.(create_all|drop_all|reflect)$", call["name"]):
                        edge(uid, "res:database", "uses", "code", lines=[call["line"]], evidence=["call"])
        code_tables = {table for statement in (xray["sql"] if xray else []) for table in statement["tables"]}
        code_tables |= {key[1][6:] for key in edges if key[0] == uid and key[2] == "sql"}
        for table, status in text_table_mentions(unit["architecture_text"], set(known_tables)).items():
            if status != "positive":
                continue
            quote = arch_quote(unit["architecture_text"], rf"(?<![\w.]){re.escape(table)}(?!\w)")
            if table in code_tables:
                edges[(uid, f"table:{table}", "sql")]["provenance"] = "confirmed"
                edges[(uid, f"table:{table}", "sql")].setdefault("quote", quote)
            else:
                edge(uid, f"table:{table}", "sql", "annotation", quote=quote)
        if xray:
            for call in xray["calls"]:
                # A CRUD helper bound to a model: `user_crud.create(...)` acts on the users table, whether or not
                # the helper class itself is in the index.
                if model_tables and "." in call["name"]:
                    root_name = call["name"].split(".")[0]
                    bound = crud_models(unit["context_text"]).get(root_name) or crud_models(
                        resolver.owner_context(unit, xray, root_name)).get(root_name)
                    if bound and bound in model_tables:
                        op = ORM_OPS.get(call["name"].rsplit(".", 1)[-1], "SELECT")
                        edge(uid, f"table:{model_tables[bound]}", "sql", "code", lines=[call["line"]], ops=[op],
                             evidence=["orm"])
                        table_stores[model_tables[bound]].add("database")
                target = resolver.resolve(unit, xray, call["name"])
                if target is not None and str(target["id"]) != uid:
                    tid = str(target["id"])
                    method = call["name"].rsplit(".", 1)[-1]
                    via = "enqueue" if method in ENQUEUE_METHODS and "." in call["name"] else "call"
                    if any(item["call"] == call["name"] and item["line"] == call["line"] for item in xray.get("scheduled", [])):
                        via = "scheduled"
                    edge(uid, tid, "calls", "code", lines=[call["line"]], evidence=[via])
                    calls_out[uid].add(tid)
                    calls_in[tid].add(uid)
                    if via == "enqueue":
                        # Enqueuing talks to the broker in the CALLER: a broker outage fails `.delay()` here,
                        # before the worker (and the task body) ever runs.
                        broker = task_broker(target["context_text"], target["source_code"])
                        if broker:
                            edge(uid, f"res:{broker}", "uses", "code", lines=[call["line"]], evidence=["call"])
                        edge(uid, "res:celery", "uses", "code", lines=[call["line"]], evidence=["call"])
            for item in xray.get("scheduled", []):
                # `background_tasks.add_task(send_report, q)` passes the function without calling it here.
                target = resolver.resolve(unit, xray, item["call"])
                if target is not None and str(target["id"]) != uid:
                    tid = str(target["id"])
                    edge(uid, tid, "calls", "code", lines=[item["line"]], evidence=["scheduled"])
                    calls_out[uid].add(tid)
                    calls_in[tid].add(uid)
            # Framework dependency injection (FastAPI `Depends(get_db)`, `Security(...)`): the framework
            # calls these on every request, so for impact purposes the handler depends on them.
            if (unit.get("language") or "python") == "python":
                unused = {item["dependency"] for item in (xray or {}).get("unused_injections", [])}
                for name, offset in injected_dependencies(unit["source_code"]):
                    target = resolver.resolve(unit, xray, name)
                    if target is not None and str(target["id"]) != uid:
                        tid = str(target["id"])
                        # `db = Depends(get_db)` that the body never reads: the framework still resolves it per
                        # request, so a failure there still fails this handler; but nothing here uses the value.
                        edge(uid, tid, "calls", "code", lines=[unit["start_line"] + offset],
                             evidence=["injected_unused" if name in unused else "injected"])
                        calls_out[uid].add(tid)
                        calls_in[tid].add(uid)

    used_resources = {edge_data["target"][4:] for edge_data in edges.values() if edge_data["target"].startswith("res:")}
    # `Depends(...)` defaults only run when the framework resolves the function: as a route handler, or as a
    # dependency injected into one. Called directly (`add_new_role_in_org(email, role, dom, db)`), the default
    # is inert, so its injected edges are dropped.
    resolved = {uid for uid, xray in xrays.items() if xray and any(ep["kind"] in {"http", "startup"} for ep in xray["entry_points"])}
    injected_edges = [key for key, data in edges.items() if data["kind"] == "calls"
                      and set(data.get("evidence") or []) & {"injected", "injected_unused"}]
    changed = True
    while changed:
        changed = False
        for source, target, _ in injected_edges:
            if source in resolved and target not in resolved:
                resolved.add(target)
                changed = True
    for key in injected_edges:
        source, target, _ = key
        if source in resolved:
            continue
        data = edges[key]
        data["evidence"] = [kind for kind in data["evidence"] if kind not in {"injected", "injected_unused"}]
        if not data["evidence"]:
            del edges[key]
            calls_out[source].discard(target)
            calls_in[target].discard(source)
    used_resources |= {store for stores in table_stores.values() for store in stores}
    # Name the ORM node after its real engine when config makes it unambiguous (DATABASE_URL, compose image).
    engine = database_engine(analysis_source(repository), sorted({unit["context_text"] for unit in units})) \
        if "database" in used_resources else None
    for resource in sorted(used_resources):
        spec = RESOURCE_BY_ID[resource]
        label = spec.label
        if resource == "database" and engine:
            label = f"{RESOURCE_BY_ID[engine].label if engine in RESOURCE_BY_ID else engine.title()} (via ORM)"
        nodes[f"res:{resource}"] = {"id": f"res:{resource}", "type": "resource", "label": label,
                                    "resource": resource, "kind": spec.kind}
        if resource == "database" and engine:
            nodes[f"res:{resource}"]["engine"] = engine  # the ORM node IS this engine for impact analysis
    if engine and f"res:{engine}" in nodes and "res:database" in nodes:
        # Same physical database seen twice (driver/config mentions + ORM code): impact analysis on either
        # covers both, so picking "PostgreSQL" does not miss everything the ORM does.
        nodes[f"res:{engine}"]["same_as"] = "res:database"
        nodes["res:database"]["same_as"] = f"res:{engine}"
    for table in sorted({edge_data["target"][6:] for edge_data in edges.values() if edge_data["target"].startswith("table:")}):
        nodes[f"table:{table}"] = {"id": f"table:{table}", "type": "table", "label": table,
                                   "stores": sorted(table_stores.get(table, set()))}
        for store in sorted(table_stores.get(table, set())):
            edge(f"table:{table}", f"res:{store}", "stored_in", "code")
    edge_list = list(edges.values())
    for item in edge_list:
        item["lines"].sort()

    # Reverse reachability through resolved calls: who is affected when a node fails.
    def upstream(start: set[str]) -> set[str]:
        seen, queue = set(start), deque(start)
        while queue:
            for caller in calls_in.get(queue.popleft(), set()):
                if caller not in seen:
                    seen.add(caller)
                    queue.append(caller)
        return seen - start

    degree = Counter()
    for item in edge_list:
        degree[item["source"]] += 1
        degree[item["target"]] += 1
    for node_id, node in nodes.items():
        node["degree"] = degree[node_id]
        if node["type"] != "function":
            sources = {item["source"] for item in edge_list if item["target"] == node_id and item["source"] in unit_by_id}
            if node["type"] == "resource":
                for table_node in [n for n in nodes.values() if n["type"] == "table" and node.get("resource") in n["stores"]]:
                    sources |= {item["source"] for item in edge_list
                                if item["target"] == table_node["id"] and item["source"] in unit_by_id}
            # Counts are about code: doc/config sections that name a service are references, not users.
            direct = {uid for uid in sources if not is_doc_section(unit_by_id[uid])}
            node["direct_functions"] = len(direct)
            node["doc_references"] = len(sources) - len(direct)
            node["indirect_functions"] = len(upstream(direct))
        else:
            node["callers"] = len(calls_in.get(node_id, ()))
            node["callees"] = len(calls_out.get(node_id, ()))
    modules = []
    for module in sorted({unit["module"] for unit in units}):
        members = [unit for unit in units if unit["module"] == module]
        modules.append({"module": module, "file": members[0]["file_path"], "functions": len(members),
                        "doc": module_docstring(members[0]["context_text"])})
    graph = {
        "nodes": list(nodes.values()), "edges": edge_list, "modules": modules,
        "stats": {
            "functions": len(units), "resources": sum(n["type"] == "resource" for n in nodes.values()),
            "tables": sum(n["type"] == "table" for n in nodes.values()),
            "call_edges": sum(item["kind"] == "calls" for item in edge_list),
            "edges": len(edge_list),
            "provenance": dict(Counter(item["provenance"] for item in edge_list)),
            "contradictions": sum(item.get("flag") == "contradiction" for item in edge_list),
        },
        "unanalyzed": failed,
    }
    context = {"units": units, "unit_by_id": unit_by_id, "xrays": xrays, "graph": graph, "nodes": nodes,
               "edges": edge_list, "upstream": upstream, "calls_in": calls_in, "calls_out": calls_out,
               "model_tables": model_tables, "repo_root": repository.get("root_path")}
    playbooks = build_playbooks(repository, context)
    summary = build_summary(repository, context, playbooks, data_dir)
    return {"graph": graph, "summary": summary, "playbooks": playbooks, "_context": context}


# ---------------------------------------------------------------------------- summary

def is_doc_section(unit: dict) -> bool:
    """A Markdown/YAML/config section (it names things; it does not run). Module-setup code sections are code."""
    return " \u00a7 " in unit["qualname"] and (unit.get("language") or "python") not in CODE_LANGUAGES


def ref(unit: dict, line: int | None = None) -> dict:
    return {"id": str(unit["id"]), "qualname": unit["qualname"], "file": unit["file_path"],
            "line": line or unit["start_line"]}


def build_summary(repository: dict, ctx: dict, playbooks: list[dict], data_dir: Path) -> dict:
    units, xrays, graph = ctx["units"], ctx["xrays"], ctx["graph"]
    files = sorted({unit["file_path"] for unit in units})
    async_count = sum(1 for xray in xrays.values() if xray["is_async"])
    resource_nodes = sorted((node for node in graph["nodes"] if node["type"] == "resource"
                             and not (node.get("same_as") and node.get("engine") is None)),
                            key=lambda node: (-node["direct_functions"], node["label"]))
    table_nodes = [node for node in graph["nodes"] if node["type"] == "table"]
    table_rows = []
    for node in sorted(table_nodes, key=lambda node: node["label"]):
        incoming = [item for item in ctx["edges"] if item["target"] == node["id"]]
        ops = Counter(op for item in incoming for op in item["ops"])
        table_rows.append({"name": node["label"], "functions": len(incoming), "ops": dict(ops),
                           "stores": [RESOURCE_BY_ID[store].label for store in node["stores"]]})
    entry_points = []
    statuses: Counter[int] = Counter()
    unguarded = no_timeout = swallowed = broad = 0
    for unit in units:
        xray = xrays.get(str(unit["id"]))
        if not xray:
            continue
        for entry in xray["entry_points"]:
            entry_points.append({**ref(unit), "label": entry["label"], "kind": entry["kind"]})
        statuses.update(item["status"] for item in xray["raises"] if item["status"])
        external = [call for call in xray["calls"] if set(call["resources"]) - {"sql"}]
        unguarded += sum(1 for call in external if not call["guarded_by"])
        no_timeout += sum(1 for call in external if not call["has_timeout"]
                          and set(call["resources"]) & {"http", "payment_gateway", "inventory_api", "sms_gateway",
                                                        "carrier_api", "geocoding_api"})
        swallowed += sum(1 for handler in xray["handlers"] if handler["action"] == "swallows")
        broad += sum(1 for handler in xray["handlers"] if handler["broad"])
    by_complexity = sorted(((xrays[str(u["id"])]["complexity"], u) for u in units if str(u["id"]) in xrays),
                           key=lambda pair: (-pair[0], pair[1]["qualname"]))[:4]
    by_fan_in = sorted(((len(ctx["calls_in"].get(str(u["id"]), ())), u) for u in units),
                       key=lambda pair: (-pair[0], pair[1]["qualname"]))
    by_fan_in = [pair for pair in by_fan_in if pair[0] > 0][:4]
    services = [node["label"] for node in resource_nodes if node["direct_functions"]]
    sections = sum(1 for unit in units if " \u00a7 " in unit["qualname"])
    functions = len(units) - sections
    by_language: Counter[str] = Counter(unit.get("language") or "python" for unit in units)
    file_languages: dict[str, str] = {unit["file_path"]: unit.get("language") or "python" for unit in units}
    language_files = Counter(file_languages.values())
    lead = f"{functions} functions" + (f" and {sections} doc/config sections" if sections else "")
    lead += f" in {len(files)} file{'s' if len(files) != 1 else ''}"
    code_languages = [LANGUAGE_LABELS.get(lang, lang) for lang, _ in language_files.most_common()
                      if lang in CODE_LANGUAGES]
    if len(code_languages) > 1:
        lead += " (" + ", ".join(code_languages[:6]) + ("\u2026" if len(code_languages) > 6 else "") + ")"
    elif functions:
        lead += f" ({round(100 * async_count / max(1, functions))}% async)"
    if services:
        talks = ", ".join(services[:-1]) + (f" and {services[-1]}" if len(services) > 1 else services[0])
        lead += f". Talks to {talks}"
    lead += "."
    if entry_points:
        kinds = Counter(entry["kind"] for entry in entry_points)
        labels = {"http": "HTTP route", "cli": "CLI command", "event": "event handler", "task": "background task"}
        lead += " Entry points: " + ", ".join(
            f"{count} {labels.get(kind, kind)}{'s' if count != 1 else ''}" for kind, count in kinds.most_common()) + "."
    risks = []
    if unguarded:
        risks.append({"level": "warn", "text": f"{unguarded} external call{'s' if unguarded != 1 else ''} with no surrounding exception handler"})
    if no_timeout:
        risks.append({"level": "warn", "text": f"{no_timeout} network call{'s' if no_timeout != 1 else ''} without an explicit timeout"})
    if swallowed:
        risks.append({"level": "info", "text": f"{swallowed} handler{'s' if swallowed != 1 else ''} silently swallow errors (often an intentional fallback)"})
    if broad:
        risks.append({"level": "info", "text": f"{broad} broad `except Exception`/bare handler{'s' if broad != 1 else ''}"})
    if graph["stats"]["contradictions"]:
        risks.append({"level": "warn", "text": f"{graph['stats']['contradictions']} annotation/code contradiction{'s' if graph['stats']['contradictions'] != 1 else ''} in the Connections perspective"})
    incident_count = sum(1 for book in playbooks if book["kind"] == "incident")
    return {
        "repository": repository["name"],
        "source": snapshot_source(repository["root_path"], data_dir, repository.get("files")),
        "headline": lead,
        "languages": [{"id": lang, "label": LANGUAGE_LABELS.get(lang, lang), "files": language_files[lang],
                       "units": by_language[lang], "code": lang in CODE_LANGUAGES}
                      for lang, _ in language_files.most_common()],
        "counts": {"functions": functions, "sections": sections, "files": len(files), "async": async_count,
                   "languages": len(language_files),
                   "resources": len(resource_nodes), "tables": len(table_nodes),
                   "entry_points": len(entry_points), "call_edges": graph["stats"]["call_edges"],
                   "playbooks": len(playbooks), "incident_playbooks": incident_count},
        "modules": [module for module in graph["modules"]][:24],
        "dependencies": [{"id": node["resource"], "label": node["label"], "kind": node["kind"],
                          "functions": node["direct_functions"], "indirect": node["indirect_functions"],
                          "documents": node.get("doc_references", 0)}
                         for node in resource_nodes],
        "tables": table_rows,
        "entry_points": entry_points[:20],
        "error_surface": [{"status": status, "phrase": status_phrase(status), "count": count}
                          for status, count in sorted(statuses.items())],
        "hotspots": {
            "complex": [{**ref(unit), "complexity": score} for score, unit in by_complexity],
            "most_called": [{**ref(unit), "callers": count} for count, unit in by_fan_in],
        },
        "risks": risks,
        "provider": repository.get("provider"), "annotation_model": repository.get("annotation_model"),
        "indexed_at": repository["last_ingested_at"].isoformat() if repository.get("last_ingested_at") else None,
        "generated_at": datetime.now(UTC).isoformat(),
        "method": "Static AST analysis of the stored source plus the stored annotations. No AI call; "
                  "dependencies and calls are best-effort static evidence, not a runtime trace.",
    }


def status_phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "HTTP status"


# ---------------------------------------------------------------------------- playbooks

RUNBOOKS = {
    "datastore": [
        "Confirm the outage scope: connection errors vs. slow queries vs. one failing table.",
        "Check server health, connection-pool saturation and recent deploys/migrations.",
        "Look for lock contention and long-running transactions before restarting anything.",
        "Fail over or restore capacity; then confirm writes that were in flight are not duplicated.",
    ],
    "queue": [
        "Check broker availability and consumer lag/backlog growth.",
        "Pause producers that retry in tight loops; protect the broker from a retry storm.",
        "After recovery, drain the backlog gradually and inspect any dead-letter queue.",
    ],
    "storage": [
        "Check credentials/IAM, bucket policy and the provider status page for the region.",
        "Retry idempotent uploads only; confirm partial objects are cleaned up.",
    ],
    "service": [
        "Check the provider's status page and your error rate split by HTTP status.",
        "Distinguish timeouts (slow upstream) from 4xx (bad requests/credentials) and 5xx (provider failure).",
        "Stop retry storms; retry only requests that carry an idempotency key.",
        "After recovery, reconcile local records with the provider for the incident window.",
    ],
    "protocol": [
        "Identify which upstream host is failing (DNS, TLS, timeouts or HTTP errors).",
        "Check egress/network policy and recent configuration changes.",
    ],
}
RUNBOOK_EXTRA = {
    "postgresql": ["Inspect `pg_stat_activity` (idle-in-transaction, waiting) and `pg_locks` for blockers."],
    "redis": ["Check memory/eviction stats and latency; confirm whether callers fall back or fail."],
    "sqlite": ["Check for `database is locked`, disk space and file permissions on the database file."],
    "payment_gateway": ["Never retry a charge without the same idempotency key; reconcile charges vs. the ledger."],
    "smtp": ["Check relay authentication and sending limits; queued messages may need a resend."],
    "sms_gateway": ["Watch for HTTP 429 rate limiting; back off rather than resend immediately."],
    "kafka": ["Check consumer-group lag and partition leadership; verify offsets were not committed for failed work."],
    "celery": ["Check worker liveness and the broker; failing tasks with autoretry can multiply load."],
    "s3": ["Check `ClientError` codes (AccessDenied, SlowDown) in logs to separate auth from throttling."],
}
ACTION_TEXT = {
    "converts": "converts it to {detail}",
    "reraises": "re-raises it unchanged",
    "cleanup_reraise": "runs cleanup, then re-raises it",
    "swallows": "ignores it and continues (fallback)",
    "fallback": "returns a fallback result",
    "logs": "logs it and continues",
    "handles": "handles it and continues",
}


def sentences_mentioning(text: str, pattern: str) -> list[str]:
    found = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if re.search(pattern, sentence, re.I) and sentence.strip():
            found.append(sentence.strip())
    return found[:2]


def resource_handlers(xray: dict, resource: str) -> list[dict]:
    """Handlers that guard calls to ``resource`` (explicit match or broad)."""
    lines = {line for call in xray["calls"] if resource in call["resources"] for line in call["guarded_by"]}
    return [handler for handler in xray["handlers"] if handler["line"] in lines]


def severity(entry_count: int, affected: int, unhandled: int, total: int) -> tuple[str, str]:
    share = affected / total if total else 0
    if (entry_count and unhandled) or share >= 0.35:
        return "high", f"{affected} of {total} functions affected" + (
            f"; {entry_count} entry point{'s' if entry_count != 1 else ''} reachable" if entry_count else "")
    if unhandled or share >= 0.15:
        return "medium", f"{affected} functions affected; {unhandled} call site{'s' if unhandled != 1 else ''} without a handler"
    return "low", f"{affected} function{'s' if affected != 1 else ''} affected and failures are handled"


def build_playbooks(repository: dict, ctx: dict) -> list[dict]:
    units, xrays, nodes, edges = ctx["units"], ctx["xrays"], ctx["nodes"], ctx["edges"]
    unit_by_id = ctx["unit_by_id"]
    total = len(units)
    books = []
    for node in sorted((n for n in nodes.values() if n["type"] == "resource"),
                       key=lambda n: (-n["direct_functions"], n["label"])):
        resource = node["resource"]
        spec = RESOURCE_BY_ID[resource]
        tables = {n["id"] for n in nodes.values() if n["type"] == "table" and resource in n["stores"]}
        named = {item["source"] for item in edges if item["source"] in unit_by_id and (
            item["target"] == node["id"] or item["target"] in tables)}
        # Same physical server seen twice (ORM code + config/driver mentions): one playbook, not two.
        if node.get("same_as") and node.get("engine") is None:
            continue  # the engine-named config node; its ORM twin's playbook covers it
        if node.get("same_as") in nodes:
            twin = nodes[node["same_as"]]
            named |= {item["source"] for item in edges if item["source"] in unit_by_id and item["target"] == twin["id"]}
        documents = sorted(uid for uid in named if is_doc_section(unit_by_id[uid]))
        direct = sorted((uid for uid in named if not is_doc_section(unit_by_id[uid])),
            key=lambda uid: (unit_by_id[uid]["file_path"], unit_by_id[uid]["start_line"]))
        if not direct:
            continue
        indirect = sorted(ctx["upstream"](set(direct)), key=lambda uid: (unit_by_id[uid]["file_path"], unit_by_id[uid]["start_line"]))
        behavior, hardening, detection, ai_notes = [], [], [], []
        statuses: Counter[int] = Counter()
        unhandled = 0
        safeguards = set()
        for uid in direct:
            unit, xray = unit_by_id[uid], xrays.get(uid)
            if not xray:
                continue
            sites = [call for call in xray["calls"] if resource in call["resources"]]
            if not sites and resource in xray["resources"]:
                sites = []
            handlers = resource_handlers(xray, resource)
            for handler in handlers:
                text = ACTION_TEXT[handler["action"]].format(detail=handler["detail"])
                behavior.append({**ref(unit, handler["line"]),
                                 "text": f"catches {', '.join(handler['catches'])} and {text}."})
                status = STATUS_RE.search(handler["detail"]) if handler["action"] == "converts" else None
                if status:
                    statuses[int(status.group(1))] += 1
                if handler["broad"]:
                    hardening.append({**ref(unit, handler["line"]),
                                      "text": f"Broad handler also catches unrelated bugs; narrow it to {spec.label} errors."})
            bare = [call for call in sites if not call["guarded_by"]]
            if bare:
                unhandled += len(bare)
                first = bare[0]
                behavior.append({**ref(unit, first["line"]),
                                 "text": f"{len(bare)} {spec.label} call{'s' if len(bare) != 1 else ''} "
                                         f"(first: `{first['name']}()`) {'has' if len(bare) == 1 else 'have'} no handler, so the failure propagates "
                                         "to the caller (typically an HTTP 500 or task failure)."})
                hardening.append({**ref(unit, first["line"]),
                                  "text": f"Decide the intended behavior when {spec.label} fails here: map it to a clear "
                                          "status (for example 503) or a documented fallback."})
            if spec.kind in {"service", "protocol"}:
                for call in sites:
                    if not call["has_timeout"] and call["name"].split(".")[-1] in {"get", "post", "put", "patch", "delete", "request", "send"}:
                        hardening.append({**ref(unit, call["line"]),
                                          "text": f"`{call['name']}()` has no explicit timeout; a slow upstream can hold this request open."})
            if xray["retries"]:
                safeguards.add(f"Retries in `{unit['qualname']}` ({xray['retries'][0]['text']}).")
            identifiers = " ".join(xray["identifiers"]) + " " + unit["source_code"]
            if re.search(r"idempotency", identifiers, re.I):
                safeguards.add(f"`{unit['qualname']}` uses an idempotency key, so a retry with the same key is safe.")
            if re.search(r"pg_advisory|FOR UPDATE", unit["source_code"]):
                safeguards.add(f"`{unit['qualname']}` takes row/advisory locks; check `pg_locks` if it hangs.")
            if any(handler["action"] in {"swallows", "fallback"} for handler in handlers):
                safeguards.add(f"`{unit['qualname']}` degrades gracefully when {spec.label} fails.")
            for sentence in sentences_mentioning(unit["errors_text"], spec.mention if spec.mention != r"(?!)" else re.escape(spec.label)):
                ai_notes.append({**ref(unit), "text": sentence})
        entry_ids = [uid for uid in [*direct, *indirect] if nodes[uid]["entry_points"]]
        for status, count in sorted(statuses.items()):
            detection.append(f"Spike in HTTP {status} {status_phrase(status)} responses ({count} code path{'s' if count != 1 else ''} map {spec.label} errors to it).")
        if unhandled:
            detection.append(f"Unhandled exceptions/500s from {unhandled} unguarded {spec.label} call site{'s' if unhandled != 1 else ''}.")
        logs = [(unit_by_id[uid], log) for uid in direct for log in (xrays.get(uid) or {}).get("logs", [])]
        for unit, log in logs[:3]:
            detection.append(f"Log line `{log['level']}` in `{unit['qualname']}` ({unit['file_path']}:{log['line']}).")
        level, reason = severity(len(entry_ids), len(direct) + len(indirect), unhandled, total)
        books.append({
            "id": f"incident:{resource}", "kind": "incident", "resource": resource,
            "title": f"{node['label']} unavailable or slow", "severity": level, "severity_reason": reason,
            "summary": f"{len(direct)} function{'s' if len(direct) != 1 else ''} use {node['label']} directly"
                       + (f" and {len(indirect)} more reach it through calls" if indirect else "") + ".",
            "affected": [ref(unit_by_id[uid]) for uid in direct],
            "indirect": [ref(unit_by_id[uid]) for uid in indirect],
            "entry_points": [{**ref(unit_by_id[uid]), "label": nodes[uid]["entry_points"][0]["label"]} for uid in entry_ids],
            "detection": detection or [f"Errors or latency from {spec.label} in application logs/metrics."],
            "behavior": behavior,
            "safeguards": sorted(safeguards),
            "actions": [*RUNBOOKS.get(spec.kind, RUNBOOKS["service"]), *RUNBOOK_EXTRA.get(resource, [])],
            "hardening": dedupe(hardening)[:10],
            "ai_notes": ai_notes[:6],
            "documents": [ref(unit_by_id[uid]) for uid in documents][:12],
        })
    books.extend(failure_playbooks(ctx))
    for book in books:
        book["markdown"] = playbook_markdown(repository["name"], book)
    return books


def dedupe(items: list[dict]) -> list[dict]:
    seen, out = set(), []
    for item in items:
        key = (item["id"], item["line"], item["text"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def failure_playbooks(ctx: dict) -> list[dict]:
    """One playbook per observable failure signal: an HTTP status or exception type."""
    groups: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for unit in ctx["units"]:
        xray = ctx["xrays"].get(str(unit["id"]))
        if not xray:
            continue
        for item in xray["raises"]:
            if item["status"]:
                key = f"http:{item['status']}"
            else:
                name = re.match(r"[\w.]+", item["text"] or "")
                exception = name.group(0).split(".")[-1] if name else ""
                # Exception classes are CapWords; `raise self.retry(...)` is a Celery control call.
                if not exception[:1].isupper() or item["text"].startswith("re-raises"):
                    continue
                key = "exc:" + exception
            groups[key].append((unit, item))
    books = []
    for key, items in sorted(groups.items(), key=lambda pair: (pair[0].split(":")[0] != "http", pair[0])):
        kind, value = key.split(":", 1)
        if kind == "http":
            status = int(value)
            title = f"HTTP {status} {status_phrase(status)}"
            client = status < 500
            level = "low" if client else ("high" if len(items) > 2 else "medium")
            reason = "Client/validation error: usually expected, alert only on unusual spikes." if client else \
                "Server-side/upstream failure surfaced to callers."
            actions = (["Check whether a client release or integration started sending bad input.",
                        "Compare the spike with the conditions listed below to find the failing branch."]
                       if client else
                       ["Identify which upstream dependency is failing (see the incident playbooks).",
                        "Check the triggering conditions below against recent errors and deploys.",
                        "Confirm clients retry only idempotent operations."])
        else:
            title = f"{value} raised"
            level, reason = "medium", "Application exception; becomes a 500 unless a caller handles it."
            actions = ["Find the caller that should handle this exception; unhandled it surfaces as a 500 or crash.",
                       "Use the triggering conditions below to reproduce it."]
        occurrences = []
        for unit, item in items:
            occurrences.append({**ref(unit, item["line"]), "text": item["detail"] or item["text"],
                                "when": item["when"], "in_handler": item["in_handler"]})
        affected = {occurrence["id"] for occurrence in occurrences}
        indirect = ctx["upstream"](affected)
        books.append({
            "id": f"failure:{key}", "kind": "failure", "signal": key, "title": title, "severity": level,
            "severity_reason": reason,
            "summary": f"Raised at {len(occurrences)} place{'s' if len(occurrences) != 1 else ''} in "
                       f"{len(affected)} function{'s' if len(affected) != 1 else ''}"
                       + (f"; {len(indirect)} caller{'s' if len(indirect) != 1 else ''} can surface it" if indirect else "") + ".",
            "occurrences": occurrences,
            "affected": [ref(ctx["unit_by_id"][uid]) for uid in sorted(affected, key=lambda uid: ctx["unit_by_id"][uid]["file_path"])],
            "indirect": [ref(ctx["unit_by_id"][uid]) for uid in sorted(indirect, key=lambda uid: ctx["unit_by_id"][uid]["file_path"])],
            "actions": actions,
        })
    return books


def playbook_markdown(repository: str, book: dict) -> str:
    def loc(item: dict) -> str:
        return f"`{item['qualname']}` ({item['file']}:{item['line']})"

    lines = [f"## {book['title']}", "", f"*Repository:* {repository} · *Severity (heuristic):* {book['severity']} - {book['severity_reason']}",
             "", book["summary"], ""]
    if book["kind"] == "incident":
        if book["entry_points"]:
            lines += ["### Entry points affected", *[f"- {item['label']} -> {loc(item)}" for item in book["entry_points"]], ""]
        lines += ["### How you'll notice", *[f"- {item}" for item in book["detection"]], ""]
        if book["behavior"]:
            lines += ["### What the code does when it fails", *[f"- {loc(item)}: {item['text']}" for item in book["behavior"]], ""]
        if book["safeguards"]:
            lines += ["### Existing safeguards", *[f"- {item}" for item in book["safeguards"]], ""]
        lines += ["### Immediate actions (standard runbook)", *[f"{i}. {item}" for i, item in enumerate(book["actions"], 1)], ""]
        if book["hardening"]:
            lines += ["### Follow-up hardening", *[f"- {loc(item)}: {item['text']}" for item in book["hardening"]], ""]
        lines += ["### Directly affected functions", *[f"- {loc(item)}" for item in book["affected"]], ""]
        if book["indirect"]:
            lines += ["### Reached through calls", *[f"- {loc(item)}" for item in book["indirect"]], ""]
        if book["ai_notes"]:
            lines += ["### Notes from the stored 'What can go wrong' annotations (AI-written; verify)",
                      *[f"- {loc(item)}: {item['text']}" for item in book["ai_notes"]], ""]
    else:
        lines += ["### Where and when it is raised",
                  *[f"- {loc(item)}: {item['text']}" + (f" - when `{item['when']}`" if item["when"] else "") for item in book["occurrences"]], ""]
        lines += ["### First checks", *[f"{i}. {item}" for i, item in enumerate(book["actions"], 1)], ""]
        if book["indirect"]:
            lines += ["### Callers that can surface it", *[f"- {loc(item)}" for item in book["indirect"]], ""]
    lines.append("_Generated from static analysis of the indexed code and its stored annotations. "
                 "Review before relying on it in an incident._")
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------- access

def repository_insights(database: Database, name: str, viewer=None) -> dict:
    """Graph, summary and playbooks for the project ``name`` that ``viewer`` may see (cached per snapshot)."""
    repository, units = database.repository_snapshot(name, viewer)
    if repository is None:
        raise InsightsNotFound(f"Repository '{name}' was not found. Ingest it first.")
    key = fingerprint(repository, units)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            return cached
    result = build_insights(repository, units, database.settings.data_dir)
    result["fingerprint"] = key
    with _CACHE_LOCK:
        _CACHE[key] = result
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
    return result


def public(result: dict, part: str) -> dict:
    value = result[part]
    if part == "playbooks":
        return {"repository": result["summary"]["repository"], "playbooks": value, "fingerprint": result["fingerprint"],
                "generated_at": result["summary"]["generated_at"]}
    return {**value, "fingerprint": result["fingerprint"]} if isinstance(value, dict) else value


def unit_xray(database: Database, unit: dict, viewer=None) -> dict:
    """X-ray, perspective diff, grounding and resolved callers/callees for one unit."""
    xray = analyze_function(unit["source_code"], unit["start_line"], unit["context_text"], unit.get("language") or "python")
    texts = {lens: unit["annotations"][lens]["text"] for lens in ("behavior", "errors", "architecture")}
    mentions = text_mentions(texts["architecture"])
    known_tables = sorted({table for statement in xray["sql"] for table in statement["tables"]})
    callers, callees = [], []
    try:
        result = repository_insights(database, unit["repository"], viewer)
        ctx = result["_context"]
        uid = str(unit["id"])
        callees = [ref(ctx["unit_by_id"][tid]) for tid in sorted(ctx["calls_out"].get(uid, ()))]
        callers = [ref(ctx["unit_by_id"][tid]) for tid in sorted(ctx["calls_in"].get(uid, ()))]
        known_tables = sorted({node["label"] for node in ctx["nodes"].values() if node["type"] == "table"} | set(known_tables))
    except InsightsNotFound:
        pass
    table_mentions = text_table_mentions(texts["architecture"], set(known_tables))
    code_tables = {table for statement in xray["sql"] for table in statement["tables"]}
    tables = []
    for table in sorted(code_tables | {t for t, status in table_mentions.items() if status != "context"}):
        status = table_mentions.get(table)
        verdict = ("confirmed" if status == "positive" and table in code_tables else
                   "code_only" if table in code_tables and status != "negated" else
                   "contradiction" if table in code_tables else
                   "annotation_only" if status == "positive" else "agreed_absent")
        tables.append({"table": table, "verdict": verdict,
                       "ops": sorted({s["operation"] for s in xray["sql"] if table in s["tables"]}),
                       "lines": sorted({s["line"] for s in xray["sql"] if table in s["tables"]})})
    code_statuses = sorted({item["status"] for item in xray["raises"] if item["status"]})
    mentioned_statuses = sorted({int(code) for code in STATUS_RE.findall(texts["errors"]) if 400 <= int(code) <= 599})
    code_exceptions = sorted({re.match(r"[\w.]+", item["text"]).group(0).split(".")[-1] for item in xray["raises"]
                              if re.match(r"[\w.]+", item["text"] or "") and not item["text"].startswith("re-raises")}
                             | {name.split(".")[-1] for handler in xray["handlers"] for name in handler["catches"]
                                if not name.startswith("any exception")})
    mentioned_exceptions = sorted(set(EXCEPTION_RE.findall(texts["errors"])))
    errors_check = {
        "statuses": [{"value": status, "verdict": "confirmed" if status in mentioned_statuses and status in code_statuses
                      else "code_only" if status in code_statuses else "annotation_only"}
                     for status in sorted(set(code_statuses) | set(mentioned_statuses))],
        "exceptions": [{"value": name, "verdict": "confirmed" if name in mentioned_exceptions and name in code_exceptions
                        else "code_only" if name in code_exceptions else "annotation_only"}
                       for name in sorted(set(code_exceptions) | set(mentioned_exceptions))],
    }
    for item in xray["calls"]:
        item.pop("when", None)
    xray.pop("identifiers", None)
    return {
        "id": str(unit["id"]), "qualname": unit["qualname"], "file_path": unit["file_path"],
        "xray": xray,
        "perspectives": {"texts": texts, **perspective_diff(texts)},
        "grounding": {"dependencies": grounding(xray, mentions), "tables": tables, "errors": errors_check},
        "callers": callers, "callees": callees,
        "method": "Static AST analysis of the exact stored source; term comparison of the three stored annotations.",
    }


def summary_for_ingestion(database: Database, name: str, viewer=None) -> dict | None:
    try:
        return public(repository_insights(database, name, viewer), "summary")
    except Exception:  # noqa: BLE001 - a summary must never fail a successful ingestion
        return None
