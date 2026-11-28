"""Static X-ray of one stored function, plus architecture-annotation mention extraction.

Everything here reads the exact stored source with Python's AST; nothing from an indexed
repository is imported or executed. Dependency detection combines a documented lexicon of
common libraries/services with local dataflow (parameter annotations, local bindings and
``self.<attr>`` assignments in the enclosing class initializer). Results are evidence for a
reviewer, not proof of runtime behaviour or a whole-program call graph.
"""

from __future__ import annotations

import ast
import re
import textwrap
from dataclasses import dataclass

from app.parsing import call_name, exception_description, short


@dataclass(frozen=True)
class ResourceSpec:
    id: str
    label: str
    kind: str  # datastore | queue | storage | service | protocol
    mention: str = r"(?!)"  # regex over architecture annotation text
    modules: tuple[str, ...] = ()  # import prefixes that are source evidence
    identifiers: str | None = None  # regex over code identifiers (not strings/comments)
    strings: str | None = None  # regex over string constants
    sql_store: bool = False


RESOURCES: tuple[ResourceSpec, ...] = (
    ResourceSpec("postgresql", "PostgreSQL", "datastore",
                 r"\bpostgres(?:ql)?\b|\basyncpg\b|\bpsycopg\d?\b|\bpg_dump\b",
                 ("asyncpg", "psycopg", "psycopg2"), strings=r"^pg_dump$|pg_advisory", sql_store=True),
    ResourceSpec("redis", "Redis", "datastore", r"\bredis\b", ("redis", "aioredis")),
    ResourceSpec("sqlite", "SQLite", "datastore", r"\bsqlite3?\b", ("sqlite3", "aiosqlite"), sql_store=True),
    ResourceSpec("mongodb", "MongoDB", "datastore", r"\bmongo(?:db)?\b|\bmotor\b|\bpymongo\b", ("motor", "pymongo", "bson")),
    ResourceSpec("elasticsearch", "Elasticsearch", "datastore", r"\belastic ?search\b|\bopensearch\b",
                 ("elasticsearch", "opensearchpy")),
    ResourceSpec("kafka", "Kafka", "queue", r"\bkafka\b", ("aiokafka", "kafka", "confluent_kafka")),
    ResourceSpec("celery", "Celery workers", "queue", r"\bcelery\b", ("celery", "dramatiq", "rq", "huey", "arq")),
    ResourceSpec("s3", "Amazon S3", "storage", r"\bs3\b|\bboto3?\b|\bobject storage\b", ("boto3", "botocore", "aiobotocore")),
    ResourceSpec("smtp", "SMTP mail relay", "service", r"\bsmtp\b|\bmail server\b|\bemail service\b",
                 ("smtplib", "aiosmtplib", "fastapi_mail", "flask_mail", "django.core.mail", "yagmail", "emails",
                  "sendgrid", "mailjet_rest", "postmarker", "resend")),
    ResourceSpec("payment_gateway", "Payment gateway", "service",
                 r"\bpayment[- ](?:gateway|provider|processor|api|service)s?\b",
                 identifiers=r"^(?:gateway|payments_api|payment_gateway)$",
                 strings=r"^/v1/(?:payment_intents|refunds)|^/charges"),
    ResourceSpec("inventory_api", "Inventory service", "service", r"\binventory (?:service|api)\b",
                 identifiers=r"^inventory_api$"),
    ResourceSpec("sms_gateway", "SMS gateway", "service", r"\bsms (?:gateway|api|provider|service)\b",
                 identifiers=r"^SMS_GATEWAY\w*$"),
    ResourceSpec("carrier_api", "Carrier label API", "service", r"\bcarrier(?: label)? (?:api|service)\b",
                 strings=r"^/labels\b"),
    ResourceSpec("geocoding_api", "Geocoding API", "service", r"\bgeocod\w* (?:api|service|provider)\b",
                 identifiers=r"^GEOCODER_\w+$"),
    ResourceSpec("http", "HTTP client", "protocol",
                 r"\bhttpx\b|\baiohttp\b|\brequests (?:library|session|package)\b|\bhttp client\b",
                 ("httpx", "requests", "aiohttp", "urllib.request", "urllib3")),
    # An ORM session/engine: SQLAlchemy, SQLModel, Django ORM, Tortoise, Peewee, Pony. The concrete engine
    # (PostgreSQL, MySQL, SQLite...) is configured in a URL, so it is resolved per repository (see
    # app.insights.database_engine) and this generic node is renamed to it when the evidence is clear.
    ResourceSpec("database", "Database (ORM)", "datastore",
                 r"\bsqlalchemy\b|\bsqlmodel\b|\b(?:orm|database) session\b|\bdjango orm\b",
                 ("sqlalchemy", "sqlmodel", "django.db", "tortoise", "peewee", "pony.orm", "databases", "ormar",
                  "piccolo", "flask_sqlalchemy"), sql_store=True),
    # Only used when SQL is visible but no specific engine can be attributed.
    ResourceSpec("sql", "SQL database", "datastore", sql_store=True),
)
RESOURCE_BY_ID = {spec.id: spec for spec in RESOURCES}

# Exceptions whose names alone identify a dependency when the import cannot be resolved.
KNOWN_EXCEPTIONS = {
    "RedisError": "redis", "TimeoutException": "http", "RequestError": "http", "HTTPStatusError": "http",
    "RequestException": "http", "SMTPException": "smtp", "SMTPServerDisconnected": "smtp",
    "UniqueViolationError": "postgresql", "PostgresError": "postgresql", "ClientError": "s3",
    "BotoCoreError": "s3", "KafkaError": "kafka", "PyMongoError": "mongodb", "DuplicateKeyError": "mongodb",
}
BROAD_EXCEPTIONS = {"Exception", "BaseException"}
HTTP_VERBS = {"get", "post", "put", "patch", "delete", "request", "head", "send", "stream"}
LOGGER_ROOTS = {"logger", "logging", "log", "LOGGER", "LOG"}
SCHEDULE_METHODS = {"add_task", "create_task", "ensure_future", "submit", "run_in_executor", "call_soon", "call_later"}
RETRY_KEYWORDS = {"autoretry_for", "max_retries", "retry_backoff", "retry_kwargs", "retry_jitter", "default_retry_delay",
                  "retry_backoff_max", "retries", "max_attempts", "retry"}
CLIENT_FACTORIES = {
    "connect", "client", "resource", "from_url", "create_pool", "acquire", "cursor", "pipeline",
    "session", "Session", "get_connection", "pool",
}

# Require statement structure, not merely a leading verb: "Delete old backups" is prose.
SQL_START = re.compile(
    r"^\s*(?:(SELECT)\b[\s\S]+?\bFROM\b|(INSERT)\s+INTO\b|(UPDATE)\s+[\w.\"]+\s+SET\b|(DELETE)\s+FROM\b"
    r"|(WITH)\s+\w+\s+AS\s*\(|(CREATE)\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW)\b|(ALTER)\s+TABLE\b"
    r"|(DROP)\s+(?:TABLE|INDEX|VIEW)\b|(TRUNCATE)\b\s+\w|(MERGE)\s+INTO\b|(SELECT)\s+[\w$(]+)", re.I,
)
SQL_TABLE = re.compile(
    r"\b(FROM|INTO|UPDATE|JOIN|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+([A-Za-z_][\w.]*)(\s*\()?", re.I,
)
SQL_NOT_TABLES = {"select", "set", "values", "only", "lateral", "unnest", "generate_series", "where", "exists"}

NEGATION = re.compile(r"^(?:no|not|never|none|without|neither|nor|absent|lacks?|cannot)$|n't$", re.I)
COPULAS = {"is", "are", "was", "were", "does", "do", "did", "has", "have", "appears", "seems"}
CONTEXT_CUE = re.compile(
    r"\bmodule(?:-level)?\s+(?:context|imports?|docstring|bindings)\b|\bimports?\s+provide\s+context\b"
    r"|\bcontext\s+(?:also\s+)?mentions?\b|\bclass context\b|\bonly (?:imported|mentioned)\b"
    r"|\b(?:surrounding|broader|enclosing|parent|containing|wider|overall)\s+(?:module|file|class|codebase|service)\b"
    r"|\belsewhere\s+in\s+the\b|\brest\s+of\s+the\s+(?:module|file)\b|\bresides\s+in\b"
    r"|\b(?:the|this)\s+module\s+(?:also\s+)?(?:interacts|uses|relies|imports|mentions|references|talks|connects)\b", re.I,
)
CLAUSE_SPLIT = re.compile(
    r"\s*;\s*|,\s*(?:but|while|whereas|although|though|however)\s+"
    r"|\s+(?:but|whereas|although|though|however)\s+", re.I,
)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
TABLE_CUE = re.compile(r"\btables?\b|\bledger\b|\bsql\b|\bquer(?:y|ies|ied)\b|\binsert|\bupdat|\bselect|\bdelet|\brows?\b", re.I)


def module_resource(module: str) -> str | None:
    for spec in RESOURCES:
        if any(module == prefix or module.startswith(prefix + ".") for prefix in spec.modules):
            return spec.id
    return None


def import_bindings(nodes) -> dict[str, str]:
    """Local name -> fully qualified imported object/module, from Import/ImportFrom nodes."""
    bindings: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    bindings[root] = root if "." in alias.name else alias.name
                    if "." in alias.name:
                        bindings.setdefault(alias.name, alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = ("." * node.level) + (node.module or "")
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{module}.{alias.name}" if module else alias.name
    return bindings


def _section(context: str, header: str, stop: str) -> str:
    match = re.search(re.escape(header) + r"\n(.*?)(?=\n" + stop + r"|\Z)", context, re.S)
    return match.group(1) if match else ""


def context_imports(context: str) -> dict[str, str]:
    nodes = []
    for line in _section(context, "Module imports:", r"Module bindings").splitlines():
        try:
            nodes.extend(ast.parse(line.strip()).body)
        except SyntaxError:
            continue
    return import_bindings(nodes)


def context_bindings(context: str) -> dict[str, str]:
    """Module-level string constants (as recorded statically by the parser)."""
    values: dict[str, str] = {}
    for line in _section(context, "Module bindings (static, not executed):", r"Enclosing class:").splitlines():
        try:
            node = ast.parse(line.strip()).body[0]
        except (SyntaxError, IndexError):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else getattr(node, "target", None)
        value = getattr(node, "value", None)
        if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
            values[target.id] = value.value
    return values


def module_clients(context: str, imports: dict[str, str]) -> dict[str, set[str]]:
    """Module-level client objects, e.g. ``celery_app = Celery(...)`` or ``_r = redis.Redis()``."""
    resolver = Resolver(imports)
    clients: dict[str, set[str]] = {}
    for line in _section(context, "Module bindings (static, not executed):", r"Enclosing class:").splitlines():
        try:
            node = ast.parse(line.strip()).body[0]
        except (SyntaxError, IndexError):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else getattr(node, "target", None)
        value = getattr(node, "value", None)
        if isinstance(target, ast.Name) and isinstance(value, ast.Call):
            resources = resolver.expr_resources(value)
            if resources:
                clients[target.id] = resources
    return clients


def parse_fragment(text: str) -> ast.Module | None:
    """Parse possibly-truncated context source, dropping trailing lines until it parses."""
    lines = textwrap.dedent(text).splitlines()
    for end in range(len(lines), max(0, len(lines) - 60), -1):
        try:
            return ast.parse("\n".join(lines[:end]))
        except SyntaxError:
            continue
    return None


def root_name(node: ast.AST) -> str | None:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def self_attribute(node: ast.AST) -> str | None:
    """``self.session.post`` -> ``session``."""
    chain = []
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        if isinstance(node, ast.Attribute):
            chain.append(node.attr)
        node = node.func if isinstance(node, ast.Call) else node.value
    if isinstance(node, ast.Name) and node.id in {"self", "cls"} and chain:
        return chain[-1]
    return None


def annotation_names(node: ast.AST | None) -> list[str]:
    if node is None:
        return []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            node = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return []
    names = []
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.append(child.id)
        elif isinstance(child, ast.Attribute):
            dotted = call_name(child)
            names.append(dotted)
    return names


class Resolver:
    """Map expressions to dependency ids using imports, annotations and local bindings."""

    def __init__(self, imports: dict[str, str]):
        self.imports = imports
        self.params: dict[str, set[str]] = {}
        self.param_classes: dict[str, set[str]] = {}
        self.local_classes: dict[str, str] = {}
        self.locals: dict[str, set[str]] = {}
        self.self_attrs: dict[str, set[str]] = {}
        self.module_clients: dict[str, set[str]] = {}

    def name_resources(self, name: str) -> set[str]:
        found = set()
        if name in self.imports:
            resource = module_resource(self.imports[name])
            if resource:
                found.add(resource)
        found |= self.params.get(name, set()) | self.locals.get(name, set()) | self.module_clients.get(name, set())
        for spec in RESOURCES:
            if spec.identifiers and re.search(spec.identifiers, name):
                found.add(spec.id)
        return found

    def dotted_resources(self, dotted: str) -> set[str]:
        root = dotted.split(".")[0]
        found = self.name_resources(root)
        if root in self.imports:
            resource = module_resource(self.imports[root] + dotted[len(root):])
            if resource:
                found.add(resource)
        return found

    def expr_resources(self, node: ast.AST) -> set[str]:
        attribute = self_attribute(node)
        if attribute is not None:
            found = set(self.self_attrs.get(attribute, set()))
            for spec in RESOURCES:
                if spec.identifiers and re.search(spec.identifiers, attribute):
                    found.add(spec.id)
            return found
        root = root_name(node)
        if root is None:
            return set()
        dotted = call_name(node.func) if isinstance(node, ast.Call) else call_name(node)
        return self.dotted_resources(dotted if dotted.startswith(root) else root)

    def annotation_resources(self, annotation: ast.AST | None) -> set[str]:
        found = set()
        for name in annotation_names(annotation):
            found |= self.dotted_resources(name)
        return found


def initializer_attributes(context: str, imports: dict[str, str]) -> dict[str, set[str]]:
    blocks = re.findall(r"Initializer \(context only\):\n(.*?)(?=\nEnclosing class:|\Z)", context, re.S)
    if not blocks or not blocks[-1].strip():
        return {}
    tree = parse_fragment(blocks[-1])
    if tree is None:
        return {}
    resolver = Resolver(imports)
    attributes: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "__init__":
            for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
                resources = resolver.annotation_resources(arg.annotation)
                if resources:
                    resolver.params[arg.arg] = resources
            for child in ast.walk(node):
                if isinstance(child, (ast.Assign, ast.AnnAssign)):
                    targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                    if child.value is None:
                        continue
                    resources = set()
                    for part in ast.walk(child.value):
                        if isinstance(part, (ast.Name, ast.Attribute, ast.Call)):
                            resources |= resolver.expr_resources(part)
                    for target in targets:
                        if (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                                and target.value.id == "self" and resources):
                            attributes.setdefault(target.attr, set()).update(resources)
    return attributes


def parse_function(source: str):
    """Return (function node, AST line offset). Methods/nested functions are indented."""
    prefix = 0
    text = source
    if source[:1].isspace():
        text, prefix = "if True:\n" + source, 1
    tree = ast.parse(text)
    node = tree.body[0].body[0] if prefix else tree.body[0]
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ValueError("Stored source is not a single function definition.")
    return node, prefix


def http_status(node: ast.AST | None) -> int | None:
    if not isinstance(node, ast.Call):
        return None
    for keyword in node.keywords:
        if keyword.arg == "status_code" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, int):
            return keyword.value.value
    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, int):
        value = node.args[0].value
        return value if 100 <= value <= 599 else None
    return None


def raise_detail(node: ast.AST | None) -> str:
    if isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg == "detail":
                return short(keyword.value, 160).strip("'\"")
        if node.args:
            first = node.args[-1] if http_status(node) is not None and len(node.args) > 1 else node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                return first.value[:160]
            return short(first, 160)
    return ""


def sql_info(text: str) -> dict | None:
    match = SQL_START.search(text)
    if not match:
        return None
    tables = []
    for keyword, table, call in SQL_TABLE.findall(text):
        name = table.split(".")[-1].lower()
        # "FROM unnest(...)" is a function; "INSERT INTO t (cols)" / "CREATE TABLE t (...)" are tables.
        if (call and keyword.upper() in {"FROM", "JOIN"}) or name in SQL_NOT_TABLES:
            continue
        if name not in tables:
            tables.append(name)
    operation = next(group for group in match.groups() if group).upper()
    if operation == "WITH":
        later = re.findall(r"\b(INSERT|UPDATE|DELETE|SELECT)\b", text, re.I)
        operation = later[-1].upper() if later else "SELECT"
    return {"operation": operation, "tables": tables, "statement": " ".join(text.split())[:220]}


ENTRY_ROUTE = re.compile(r"(?:^|\.)(get|post|put|patch|delete|websocket|route|api_route)$")


def scheduled_callable(node: ast.Call, attribute: str | None) -> ast.AST | None:
    """The callable a scheduling call defers (or None). Only receivers that are plausibly schedulers count."""
    if attribute not in SCHEDULE_METHODS or not node.args:
        return None
    receiver = call_name(node.func.value) if isinstance(node.func, ast.Attribute) else ""
    if attribute == "add_task" and not re.search(r"background|tasks?$", receiver, re.I):
        return None
    if attribute == "submit" and not re.search(r"executor|pool", receiver, re.I):
        return None
    if attribute in {"run_in_executor", "call_later"}:
        args = node.args[1:]  # (executor, fn, ...) / (delay, fn, ...)
    else:
        args = node.args
    return args[0] if args and isinstance(args[0], (ast.Name, ast.Attribute, ast.Call)) else None


class XRayVisitor(ast.NodeVisitor):
    def __init__(self, resolver: Resolver, offset: int, string_constants: dict[str, str]):
        self.resolver = resolver
        self.offset = offset
        self.module_strings = string_constants
        self.try_stack: list[list[dict]] = []
        self.conditions: list[str] = []
        self.current_handler: list[dict] = []
        self.handler_depth = 0
        self.calls: list[dict] = []
        self.raises: list[dict] = []
        self.handlers: list[dict] = []
        self.guards: list[dict] = []
        self.returns: list[dict] = []
        self.sql: list[dict] = []
        self.timeouts: list[dict] = []
        self.retries: list[dict] = []
        self.logs: list[dict] = []
        self.nested: list[dict] = []
        # Work handed to something that runs it AFTER this function returns (FastAPI/Starlette
        # BackgroundTasks, asyncio.create_task, executors): failures there never reach this caller.
        self.scheduled: list[dict] = []
        self.loaded_names: set[str] = set()
        self.evidence: dict[str, dict] = {}
        self.complexity = 1
        self.identifiers: set[str] = set()

    def line(self, node: ast.AST) -> int:
        return node.lineno + self.offset

    def add_evidence(self, resource: str, line: int, kind: str) -> None:
        entry = self.evidence.setdefault(resource, {"lines": set(), "evidence": set()})
        entry["lines"].add(line)
        entry["evidence"].add(kind)

    # Nested scopes are separate indexed functions; record only their existence.
    def visit_FunctionDef(self, node) -> None:
        self.nested.append({"name": node.name, "line": self.line(node)})

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node) -> None:
        self.nested.append({"name": node.name, "line": self.line(node)})

    def visit_Lambda(self, node) -> None:
        self.generic_visit(node)

    def handler_info(self, handler: ast.ExceptHandler) -> dict:
        names = [] if handler.type is None else (
            [call_name(item) for item in handler.type.elts] if isinstance(handler.type, ast.Tuple) else [call_name(handler.type)]
        )
        resources = set()
        for name in names:
            found = self.resolver.dotted_resources(name)
            if not found and name.split(".")[-1] in KNOWN_EXCEPTIONS:
                found = {KNOWN_EXCEPTIONS[name.split(".")[-1]]}
            resources |= found
        broad = handler.type is None or any(name.split(".")[-1] in BROAD_EXCEPTIONS for name in names)
        raises = [child for child in ast.walk(ast.Module(body=handler.body, type_ignores=[])) if isinstance(child, ast.Raise)]
        statements = [stmt for stmt in handler.body if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))]
        logs = any(isinstance(child, ast.Call) and root_name(child.func) in LOGGER_ROOTS
                   for child in ast.walk(ast.Module(body=handler.body, type_ignores=[])))
        if raises:
            converting = [item for item in raises if item.exc is not None]
            if converting:
                status = http_status(converting[0].exc)
                action = "converts"
                detail = exception_description(converting[0].exc)
                if status is not None:
                    detail = f"HTTP {status}: {raise_detail(converting[0].exc)}"
            else:
                action = "cleanup_reraise" if len(statements) > 1 else "reraises"
                detail = "runs cleanup, then re-raises" if action == "cleanup_reraise" else "re-raises unchanged"
        elif statements and all(isinstance(stmt, (ast.Pass, ast.Continue)) for stmt in statements):
            action, detail = "swallows", "ignores the error and continues"
        elif any(isinstance(child, ast.Return) for child in ast.walk(ast.Module(body=handler.body, type_ignores=[]))):
            action, detail = "fallback", "returns a fallback result"
        elif logs:
            action, detail = "logs", "logs the error and continues"
        else:
            action, detail = "handles", "handles the error and continues"
        return {
            "line": self.line(handler), "catches": names or ["any exception (bare except)"],
            "resources": sorted(resources), "broad": broad, "action": action, "detail": detail,
        }

    def visit_Try(self, node) -> None:
        handlers = [self.handler_info(handler) for handler in node.handlers]
        self.handlers.extend(handlers)
        self.complexity += len(node.handlers)
        self.try_stack.append(handlers)
        for statement in node.body:
            self.visit(statement)
        self.try_stack.pop()
        for handler in node.handlers:
            info = handlers[node.handlers.index(handler)]
            self.handler_depth += 1
            self.current_handler.append(info)
            for statement in handler.body:
                self.visit(statement)
            self.current_handler.pop()
            self.handler_depth -= 1
        for statement in [*node.orelse, *node.finalbody]:
            self.visit(statement)

    visit_TryStar = visit_Try

    def guarding(self, resources: set[str]) -> list[int]:
        lines = []
        for handlers in self.try_stack:
            for handler in handlers:
                if handler["broad"] or set(handler["resources"]) & resources or (
                    not handler["resources"] and any(name.split(".")[-1] in {"ConnectionError", "TimeoutError", "OSError"}
                                                     for name in handler["catches"])
                ):
                    lines.append(handler["line"])
        return lines

    def visit_Call(self, node: ast.Call) -> None:
        name = call_name(node.func)
        line = self.line(node)
        resources = self.resolver.expr_resources(node)
        attribute = node.func.attr if isinstance(node.func, ast.Attribute) else None
        receiver = self_attribute(node.func) if isinstance(node.func, ast.Attribute) else None
        if receiver and attribute in HTTP_VERBS and re.search(r"session|client|http|api", receiver, re.I):
            resources.add("http")
        has_timeout = any(keyword.arg == "timeout" for keyword in node.keywords)
        call = {"name": name, "line": line, "resources": sorted(resources), "guarded_by": [],
                "has_timeout": has_timeout, "in_handler": self.handler_depth > 0,
                "when": self.conditions[-1] if self.conditions else ""}
        scheduled = scheduled_callable(node, attribute)
        if scheduled is not None:
            # `background_tasks.add_task(fm.send_message, msg)`, `asyncio.create_task(notify(q))`,
            # `loop.run_in_executor(None, crunch)`: that callable runs after this function has moved on.
            target = scheduled.func if isinstance(scheduled, ast.Call) else scheduled
            self.scheduled.append({"line": line, "via": name, "call": call_name(target),
                                   "resources": sorted(self.resolver.expr_resources(target))})
        # Guards are recorded for every call (broad handlers protect calls to other project functions
        # too, e.g. `try: task.delay(...) except Exception`); consumers filter on `resources` themselves.
        call["guarded_by"] = self.guarding(resources)
        if resources:
            for resource in resources:
                self.add_evidence(resource, line, "call")
        self.calls.append(call)
        root = root_name(node.func)
        if root in LOGGER_ROOTS and attribute:
            self.logs.append({"line": line, "level": attribute, "text": short(node, 140)})
        for keyword in node.keywords:
            if keyword.arg == "timeout":
                self.timeouts.append({"line": line, "call": name, "value": short(keyword.value, 40)})
        if name.endswith("wait_for") and len(node.args) >= 2:
            self.timeouts.append({"line": line, "call": name, "value": short(node.args[1], 40)})
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        if self.current_handler:
            handler = self.current_handler[-1]
            when = f"on {', '.join(handler['catches'])} (except at line {handler['line']})"
        else:
            when = self.conditions[-1] if self.conditions else ""
        self.raises.append({
            "line": self.line(node), "text": exception_description(node.exc), "status": http_status(node.exc),
            "detail": raise_detail(node.exc), "in_handler": self.handler_depth > 0, "when": when,
        })
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        self.returns.append({"line": self.line(node), "text": short(node.value, 120)})
        self.generic_visit(node)

    def _guard(self, node, test) -> None:
        self.guards.append({"line": self.line(node), "text": short(test, 120)})
        self.complexity += 1

    def visit_If(self, node) -> None:
        self._guard(node, node.test)
        self.visit(node.test)
        test = short(node.test, 120)
        self.conditions.append(test)
        for statement in node.body:
            self.visit(statement)
        self.conditions[-1] = f"not ({test})"
        for statement in node.orelse:
            self.visit(statement)
        self.conditions.pop()

    def visit_While(self, node) -> None:
        self._guard(node, node.test)
        self.visit(node.test)
        self.conditions.append(f"while {short(node.test, 110)}")
        for statement in [*node.body, *node.orelse]:
            self.visit(statement)
        self.conditions.pop()

    def visit_Assert(self, node) -> None:
        self.guards.append({"line": self.line(node), "text": "assert " + short(node.test, 110)})
        self.generic_visit(node)

    def visit_For(self, node) -> None:
        self.complexity += 1
        target = short(node.target, 40)
        if re.search(r"attempt|retry|tries", target, re.I):
            self.retries.append({"line": self.line(node), "text": f"retry loop: for {target} in {short(node.iter, 60)}"})
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_IfExp(self, node) -> None:
        self.complexity += 1
        self.generic_visit(node)

    def visit_BoolOp(self, node) -> None:
        self.complexity += len(node.values) - 1
        self.generic_visit(node)

    def visit_Match(self, node) -> None:
        self.complexity += len(node.cases)
        self.guards.append({"line": self.line(node), "text": "match " + short(node.subject, 100)})
        self.generic_visit(node)

    def visit_comprehension(self, node) -> None:
        self.complexity += len(node.ifs)
        self.generic_visit(node)

    def bind(self, target: ast.AST, value: ast.AST | None) -> None:
        """Track client aliases/constructors (``s = smtplib.SMTP(...)``), not call results.

        ``response = await gateway.post(...)`` binds a response, so ``response.json()`` must
        not be counted as another gateway call.
        """
        if value is None or not isinstance(target, ast.Name):
            return
        if isinstance(value, ast.Await):
            value = value.value
        if isinstance(value, ast.Call):
            last = call_name(value.func).split(".")[-1]
            if last[:1].isupper():
                self.resolver.local_classes[target.id] = last
            if not (last[:1].isupper() or last in CLIENT_FACTORIES):
                return
        elif not isinstance(value, (ast.Name, ast.Attribute)):
            return
        resources = self.resolver.expr_resources(value)
        if resources:
            self.resolver.locals.setdefault(target.id, set()).update(resources)

    def visit_Assign(self, node) -> None:
        for target in node.targets:
            self.bind(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node) -> None:
        self.bind(node.target, node.value)
        self.generic_visit(node)

    def visit_With(self, node) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self.bind(item.optional_vars, item.context_expr)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_Name(self, node: ast.Name) -> None:
        self.identifiers.add(node.id)
        if isinstance(node.ctx, ast.Load):
            self.loaded_names.add(node.id)
        for resource in self.resolver.name_resources(node.id) - set(self.resolver.locals.get(node.id, set())):
            self.add_evidence(resource, self.line(node), "name")
        if node.id in self.module_strings:
            info = sql_info(self.module_strings[node.id])
            if info:
                self.sql.append({"line": self.line(node), **info, "via": node.id})

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.identifiers.add(node.attr)
        self.generic_visit(node)

    def check_string(self, text: str, line: int) -> None:
        info = sql_info(text)
        if info:
            self.sql.append({"line": line, **info})
        for spec in RESOURCES:
            if spec.strings and re.search(spec.strings, text.strip()):
                self.add_evidence(spec.id, line, "string")

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.check_string(node.value, self.line(node))

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        text = "".join(part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}" for part in node.values)
        self.check_string(text, self.line(node))
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                self.visit(part.value)


def entry_points(node, calls: list[dict]) -> list[dict]:
    found = []
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = call_name(target)
        first = decorator.args[0] if isinstance(decorator, ast.Call) and decorator.args else None
        argument = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
        verb = ENTRY_ROUTE.search(name)
        root = name.split(".")[0]
        if verb and (root.lower().endswith(("router", "app", "api", "bp", "blueprint")) or root in {"app", "router"}):
            method = verb.group(1).upper()
            method = "WEBSOCKET" if method == "WEBSOCKET" else method
            found.append({"kind": "http", "label": f"HTTP {method} {argument or ''}".strip()})
        elif name.split(".")[-1] in {"task", "shared_task"}:
            found.append({"kind": "task", "label": "Celery task"})
        elif re.search(r"event|subscribe|consumer|handler|listen", name, re.I) and argument:
            found.append({"kind": "event", "label": f"Event handler: {argument}"})
        elif name.split(".")[-1] in {"command", "group"}:
            found.append({"kind": "cli", "label": "CLI command"})
    if node.name == "main" and any(call["name"].startswith("argparse") or call["name"].endswith("parse_args") for call in calls):
        found.append({"kind": "cli", "label": "CLI entry point"})
    return found


def startup_hooks(name: str, context_text: str) -> list[dict]:
    """`FastAPI(lifespan=fn)`, `Starlette(on_startup=[fn])`, `app.add_event_handler("startup", fn)`."""
    block = context_text.split("Module bindings", 1)[-1]
    if re.search(rf"\blifespan\s*=\s*{re.escape(name)}\b|\bon_startup\s*=\s*\[[^\]]*\b{re.escape(name)}\b"
                 rf"|add_event_handler\(\s*['\"]startup['\"]\s*,\s*{re.escape(name)}\b", block):
        return [{"kind": "startup", "label": "App startup"}]
    return []


def analyze_function(source: str, start_line: int, context_text: str = "", language: str = "python") -> dict:
    """Return a JSON-ready X-ray of one function's exact source (any indexed language)."""
    if language != "python":
        from app.xray_multi import xray_source  # tree-sitter based; same output shape
        return xray_source(source, start_line, context_text, language)
    node, prefix = parse_function(source)
    offset = start_line - 1 - prefix
    imports = context_imports(context_text)
    local_imports = [child for child in ast.walk(node) if isinstance(child, (ast.Import, ast.ImportFrom))]
    imports.update(import_bindings(local_imports))
    resolver = Resolver(imports)
    resolver.self_attrs = initializer_attributes(context_text, imports)
    resolver.module_clients = module_clients(context_text, imports)
    visitor = XRayVisitor(resolver, offset, context_bindings(context_text))
    def_line = node.lineno + offset
    params = []
    arguments = node.args
    for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs,
                *([arguments.vararg] if arguments.vararg else []), *([arguments.kwarg] if arguments.kwarg else [])]:
        resources = resolver.annotation_resources(arg.annotation)
        if resources:
            resolver.params[arg.arg] = resources
            for resource in resources:
                visitor.add_evidence(resource, def_line, "type")
        classes = {name.split(".")[-1] for name in annotation_names(arg.annotation) if name[:1].isupper()}
        if classes:
            resolver.param_classes[arg.arg] = classes
        params.append({"name": arg.arg, "annotation": short(arg.annotation, 80) if arg.annotation else "",
                       "resources": sorted(resources)})
    decorators = []
    for decorator in node.decorator_list:
        decorators.append({"line": decorator.lineno + offset, "text": "@" + short(decorator, 120)})
        visitor.visit(decorator)
        name = call_name(decorator.func if isinstance(decorator, ast.Call) else decorator)
        retry_keywords = [keyword for keyword in (decorator.keywords if isinstance(decorator, ast.Call) else [])
                          if keyword.arg in RETRY_KEYWORDS and not (isinstance(keyword.value, ast.Constant)
                                                                    and keyword.value.value in (0, None, False))]
        if "retry" in name.lower() or retry_keywords:
            visitor.retries.append({"line": decorator.lineno + offset, "text": "retry decorator: @" + short(decorator, 100),
                                    "policy": {keyword.arg: short(keyword.value, 60) for keyword in retry_keywords},
                                    "automatic": "autoretry_for" in {k.arg for k in retry_keywords} or "retry" in name.lower()})
    for default in [*arguments.defaults, *[item for item in arguments.kw_defaults if item is not None]]:
        visitor.visit(default)
    visitor.loaded_names.clear()  # from here on, only names the BODY reads
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]  # The docstring is prose, not SQL or a service reference.
    for statement in body:
        visitor.visit(statement)
    # Framework-injected parameters (`db: Session = Depends(get_db)`) the body never reads: the framework still
    # resolves them per request, but the function itself does no work with them.
    injected = {}
    for arg, default in zip(reversed([*arguments.posonlyargs, *arguments.args]), reversed(arguments.defaults), strict=False):
        injected[arg.arg] = default
    injected.update({arg.arg: default for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True) if default is not None})
    unused_injections = []
    for param, default in injected.items():
        if isinstance(default, ast.Call) and call_name(default.func).split(".")[-1] in {"Depends", "Security", "Inject"} \
                and default.args and param not in visitor.loaded_names:
            unused_injections.append({"param": param, "dependency": call_name(default.args[0]), "line": default.lineno + offset})
    # SQL implies a SQL datastore; attribute it to a known engine when possible.
    if visitor.sql:
        stores = [resource for resource in visitor.evidence if RESOURCE_BY_ID[resource].sql_store]
        if not stores:
            module_stores = {module_resource(module) for module in imports.values()} & {"postgresql", "sqlite"}
            stores = sorted(module_stores) or ["sql"]
        for store in stores:
            for statement in visitor.sql:
                visitor.add_evidence(store, statement["line"], "sql")
    unguarded = [
        {"line": call["line"], "call": call["name"], "resources": call["resources"]}
        for call in visitor.calls if call["resources"] and not call["guarded_by"]
    ]
    prefix_word = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    signature = f"{prefix_word} {node.name}({ast.unparse(node.args)})"
    if node.returns is not None:
        signature += f" -> {short(node.returns)}"
    resources = {
        resource: {"lines": sorted(entry["lines"]), "evidence": sorted(entry["evidence"])}
        for resource, entry in sorted(visitor.evidence.items())
    }
    marks: dict[int, list[dict]] = {}

    def mark(line: int, kind: str, label: str, resource: str | None = None) -> None:
        marks.setdefault(line, []).append({"kind": kind, "label": label, **({"resource": resource} if resource else {})})

    for call in visitor.calls:
        for resource in call["resources"]:
            mark(call["line"], "io", f"{RESOURCE_BY_ID[resource].label}: {call['name']}()", resource)
    for statement in visitor.sql:
        mark(statement["line"], "sql", f"SQL {statement['operation']} {', '.join(statement['tables'])}".strip())
    for item in visitor.raises:
        mark(item["line"], "raise", ("HTTP " + str(item["status"]) + " " if item["status"] else "") + item["text"])
    for item in visitor.handlers:
        mark(item["line"], "handler", f"except {', '.join(item['catches'])}: {item['detail']}")
    for item in visitor.guards:
        mark(item["line"], "guard", item["text"])
    for item in visitor.returns:
        mark(item["line"], "return", "return " + item["text"])
    for item in visitor.timeouts:
        mark(item["line"], "timeout", f"timeout={item['value']} on {item['call']}()")
    for item in visitor.retries:
        mark(item["line"], "retry", item["text"])
    for item in visitor.logs:
        mark(item["line"], "log", f"log {item['level']}")
    for item in visitor.scheduled:
        mark(item["line"], "retry", f"runs {item['call']}() later, after this returns")
    return {
        "signature": signature,
        "name": node.name,
        "is_async": isinstance(node, ast.AsyncFunctionDef),
        "decorators": decorators,
        "params": params,
        "docstring": (ast.get_docstring(node) or "").split("\n\n", 1)[0].replace("\n", " ").strip()[:400],
        "complexity": visitor.complexity,
        "resources": resources,
        "calls": visitor.calls,
        "sql": visitor.sql,
        "raises": visitor.raises,
        "handlers": visitor.handlers,
        "guards": visitor.guards,
        "returns": visitor.returns,
        "timeouts": visitor.timeouts,
        "retries": visitor.retries,
        "scheduled": visitor.scheduled,
        "unused_injections": unused_injections,
        "logs": visitor.logs,
        "nested": visitor.nested,
        "unguarded_io": unguarded,
        "entry_points": entry_points(node, visitor.calls) + startup_hooks(node.name, context_text),
        "param_classes": {name: sorted(classes) for name, classes in resolver.param_classes.items()},
        "local_classes": dict(resolver.local_classes),
        "imports": imports,
        "identifiers": sorted(visitor.identifiers),
        "marks": {str(line): items for line, items in sorted(marks.items())},
        "language": "python",
    }


def clauses(text: str) -> list[tuple[str, bool]]:
    """(clause, sentence-is-context-only) pairs. Context cues apply to the whole sentence."""
    out = []
    for sentence in SENTENCE_SPLIT.split(text or ""):
        context = bool(CONTEXT_CUE.search(sentence))
        out.extend((part, context) for part in CLAUSE_SPLIT.split(sentence) if part and part.strip())
    return out


def mention_status(clause: str, match: re.Match, context: bool = False) -> str:
    words_before = re.findall(r"[\w']+", clause[: match.start()])[-4:]
    words_after = [word.lower() for word in re.findall(r"[\w']+", clause[match.end():])[:3]]
    # "no Redis calls", "without Redis"; "Redis is not used" / "Redis isn't". Not "Redis, not Postgres".
    after_negated = bool(words_after) and (
        words_after[0].endswith("n't")
        or (words_after[0] in COPULAS and len(words_after) > 1 and NEGATION.search(words_after[1]) is not None)
    )
    if any(NEGATION.search(word) for word in words_before) or after_negated:
        return "negated"
    if context or CONTEXT_CUE.search(clause):
        return "context"
    return "positive"


RANK = {"positive": 3, "negated": 2, "context": 1}


def text_mentions(text: str) -> dict[str, str]:
    """Dependency mentions in an architecture annotation: positive, negated or context-only.

    Heuristic sentence/clause analysis: 'no Redis operations are visible' is negated and
    'the module context mentions Redis' is context-only, so neither creates a graph edge.
    """
    result: dict[str, str] = {}
    for clause, context in clauses(text):
        for spec in RESOURCES:
            for match in re.finditer(spec.mention, clause, re.I):
                status = mention_status(clause, match, context)
                if RANK[status] > RANK.get(result.get(spec.id, ""), 0):
                    result[spec.id] = status
    return result


def text_table_mentions(text: str, known_tables: set[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for clause, context in clauses(text):
        if not TABLE_CUE.search(clause):
            continue
        for table in known_tables:
            for match in re.finditer(rf"(?<![\w.]){re.escape(table)}(?!\w)", clause, re.I):
                status = mention_status(clause, match, context)
                if RANK[status] > RANK.get(result.get(table, ""), 0):
                    result[table] = status
    return result


STOPWORDS = set("""
a about above after again against all also an and any are as at be because been before being below between both
but by can could did do does doing down during each either else few for from further had has have having here how if
in into is it its itself just may might more most must no nor not now of off on once only or other our out over own
same should so some such than that the their them then there these they this those through to too under until up
upon very via was we were what when where whether which while who whom why will with within without would you your
function method code returns return value values uses use using used call calls called visible explicit explicitly
any given based also its it's such one two three via e.g i.e etc supplied provided does it's whose
""".split())


def key_terms(text: str) -> list[str]:
    terms = []
    for raw in re.findall(r"[A-Za-z_][\w.]*[\w]|\d{3}", text or ""):
        term = raw.lower().strip(".")
        if len(term) < 3 or term in STOPWORDS:
            continue
        if term.endswith("s") and len(term) > 4 and not term.endswith("ss"):
            term = term[:-1]
        if term not in terms:
            terms.append(term)
    return terms


def perspective_diff(texts: dict[str, str]) -> dict:
    """Which key terms each perspective uses alone, shares with one lens, or shares with all."""
    sets = {lens: set(key_terms(text)) for lens, text in texts.items()}
    lenses = list(sets)
    result = {}
    for lens in lenses:
        others = [sets[other] for other in lenses if other != lens]
        unique = sets[lens] - set().union(*others)
        shared_all = sets[lens].intersection(*others) if others else set()
        ordered = key_terms(texts[lens])
        result[lens] = {
            "unique": [term for term in ordered if term in unique][:24],
            "shared_all": [term for term in ordered if term in shared_all][:24],
            "shared_some": [term for term in ordered if term not in unique and term not in shared_all][:24],
            "term_count": len(sets[lens]),
        }
    overlap = {}
    for index, first in enumerate(lenses):
        for second in lenses[index + 1:]:
            union = sets[first] | sets[second]
            overlap[f"{first}:{second}"] = round(len(sets[first] & sets[second]) / len(union), 3) if union else 0.0
    return {"lenses": result, "term_overlap": overlap}


def grounding(xray: dict, mentions: dict[str, str]) -> list[dict]:
    """Compare dependencies the architecture annotation mentions with those visible in source."""
    rows = []
    code = set(xray["resources"])
    for resource in sorted(code | set(mentions), key=lambda item: RESOURCE_BY_ID[item].label):
        status = mentions.get(resource)
        in_code = resource in code
        if in_code and status == "positive":
            verdict, note = "confirmed", "Mentioned by the AI annotation and visible in the code."
        elif in_code and status == "negated":
            verdict, note = "contradiction", "The annotation says it is not used, but the code references it. Review the code."
        elif in_code:
            verdict, note = "code_only", "Visible in the code but not named by the annotation."
        elif status == "positive":
            verdict, note = "annotation_only", "Named by the annotation but not found in this function's code. It may come from module context."
        elif status == "negated":
            verdict, note = "agreed_absent", "The annotation explicitly says it is not used here, and the code agrees."
        else:
            verdict, note = "context_only", "Only mentioned as module/class context."
        rows.append({
            "resource": resource, "label": RESOURCE_BY_ID[resource].label, "verdict": verdict, "note": note,
            "lines": xray["resources"].get(resource, {}).get("lines", []),
            "evidence": xray["resources"].get(resource, {}).get("evidence", []),
        })
    return rows
