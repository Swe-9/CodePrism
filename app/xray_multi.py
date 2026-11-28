"""Static X-ray for non-Python units (JS/TS/Go/Java/Rust/C#/PHP/Ruby/C/C++/Kotlin, chunks).

Returns the same JSON shape as ``app.analysis.analyze_function`` so the graph, summary
card, playbooks and X-ray tab work for every language. Dependency detection uses the
file's imports (per-ecosystem package names such as ``pg``, ``ioredis``, ``go-redis``,
``org.postgresql``, ``@aws-sdk/client-s3``) plus well-known client identifiers. HTTP error
detection understands ``throw new HttpException(404)``, ``res.status(404)``,
``http.Error(w, msg, http.StatusNotFound)``, Spring ``HttpStatus.NOT_FOUND`` and similar.
Best-effort static evidence; nothing is executed.
"""

from __future__ import annotations

import re

from app.analysis import sql_info
from app.languages import BY_ID, RUBY_RAISE, binding_name, call_target, parser_for, text_of

MODULE_RESOURCES = (
    (r"^(pg|postgres|pg-promise|slonik|@neondatabase/\w+|@vercel/postgres|github\.com/(jackc/pgx|lib/pq)\b.*|org\.postgresql.*|Npgsql.*|tokio_postgres.*|sqlx.*postgres.*|diesel.*pg.*)$", "postgresql"),
    (r"^(ioredis|redis|@redis/\w+|@upstash/redis|github\.com/(go-redis|redis)/.*|redis(::.*)?|StackExchange\.Redis.*|Predis.*)$", "redis"),
    (r"^(mongodb|mongoose|go\.mongodb\.org/.*|MongoDB\..*|mongodb(::.*)?|com\.mongodb.*)$", "mongodb"),
    (r"^(sqlite3|better-sqlite3|github\.com/mattn/go-sqlite3|rusqlite.*|Microsoft\.Data\.Sqlite.*)$", "sqlite"),
    (r"^(@elastic/elasticsearch|elasticsearch|github\.com/elastic/.*|Elastic\..*|org\.elasticsearch.*)$", "elasticsearch"),
    (r"^(kafkajs|node-rdkafka|github\.com/(segmentio/kafka-go|IBM/sarama|Shopify/sarama|confluentinc/.*)|org\.apache\.kafka.*|rdkafka.*|Confluent\.Kafka.*)$", "kafka"),
    (r"^(@aws-sdk/client-s3|aws-sdk|github\.com/aws/aws-sdk-go.*s3.*|software\.amazon\.awssdk\.services\.s3.*|aws_sdk_s3.*|Amazon\.S3.*)$", "s3"),
    (r"^(nodemailer|net/smtp|javax\.mail.*|jakarta\.mail.*|lettre.*|MailKit.*|System\.Net\.Mail.*|PHPMailer.*)$", "smtp"),
    (r"^(axios|node-fetch|got|undici|superagent|ky|net/http|okhttp3.*|java\.net\.http.*|reqwest.*|hyper.*|System\.Net\.Http.*|GuzzleHttp.*|faraday|httparty)$", "http"),
    (r"^(bullmq|bull|amqplib|sidekiq|resque|github\.com/hibiken/asynq)$", "celery"),
    (r"^(stripe|@stripe/\w+|github\.com/stripe/.*|com\.stripe.*|braintree)$", "payment_gateway"),
    (r"^(twilio|@vonage/\w+|messagebird)$", "sms_gateway"),
)
# Receiver identifiers whose method calls are service I/O even without a resolvable import.
RECEIVER_RESOURCES = (
    (r"^(redis|redisClient|cache|rdb|ioredis)$", "redis"),
    (r"^(pool|pgPool|pg|client|db|knex|prisma|sequelize|sql|tx|conn|jdbcTemplate|entityManager|em)$", "sql"),
    (r"^(s3|s3Client|S3Client)$", "s3"),
    (r"^(stripe|gateway|paymentGateway|payments)$", "payment_gateway"),
    (r"^(producer|consumer|kafka)$", "kafka"),
    (r"^(mongo|collection|Model)$", "mongodb"),
    (r"^(es|elastic|searchClient)$", "elasticsearch"),
    (r"^(transporter|mailer|smtp)$", "smtp"),
    (r"^(axios|http|httpClient|restTemplate|webClient|got)$", "http"),
)
GLOBAL_CALL_RESOURCES = {"fetch": "http", "sendMail": "smtp"}
DB_VERBS = {"query", "execute", "exec", "fetch", "fetchrow", "one", "many", "none", "any", "QueryRow", "QueryContext",
            "Query", "Exec", "ExecContext", "QueryRowContext", "findOne", "findMany", "findAll", "find", "create",
            "update", "upsert", "delete", "insert", "select", "raw", "save", "transaction", "$transaction"}
REDIS_VERBS = {"get", "set", "setex", "setEx", "del", "incr", "expire", "hget", "hset", "publish", "subscribe", "Get", "Set",
               "Del", "Incr", "Expire", "pipeline", "multi"}
GO_STATUS = {"StatusBadRequest": 400, "StatusUnauthorized": 401, "StatusPaymentRequired": 402, "StatusForbidden": 403,
             "StatusNotFound": 404, "StatusConflict": 409, "StatusUnprocessableEntity": 422, "StatusTooManyRequests": 429,
             "StatusInternalServerError": 500, "StatusBadGateway": 502, "StatusServiceUnavailable": 503,
             "StatusGatewayTimeout": 504}
NAMED_STATUS = {"BAD_REQUEST": 400, "UNAUTHORIZED": 401, "PAYMENT_REQUIRED": 402, "FORBIDDEN": 403, "NOT_FOUND": 404,
                "CONFLICT": 409, "UNPROCESSABLE_ENTITY": 422, "TOO_MANY_REQUESTS": 429, "INTERNAL_SERVER_ERROR": 500,
                "BAD_GATEWAY": 502, "SERVICE_UNAVAILABLE": 503, "GATEWAY_TIMEOUT": 504,
                "BadRequest": 400, "Unauthorized": 401, "Forbidden": 403, "NotFound": 404, "Conflict": 409,
                "UnprocessableEntity": 422, "InternalServerError": 500, "ServiceUnavailable": 503}
STATUS_CONTEXT = re.compile(
    r"(status|Status|abort|http\.Error|sendStatus|HttpException|HttpError|ResponseStatusException|StatusCode|createError"
    r"|Problem|BadRequest|NotFound|Unauthorized|Forbidden|Conflict|status_code|halt|render\s.*status)")
SQL_LITERAL = re.compile(r"""(?:"|'|`|\"\"\")\s*((?:SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|MERGE)\b[^"'`]{6,})""", re.I)
ROUTE_DECORATOR = re.compile(
    r"@(Get|Post|Put|Patch|Delete|All|RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping|PatchMapping"
    r"|HttpGet|HttpPost|HttpPut|HttpDelete|HttpPatch|Route)\b\s*(?:\(\s*(?:value\s*=\s*)?[\"']?([^\"')]*)[\"']?)?")
ROUTE_CALL = re.compile(r"\b(app|router|server|r|e|g|mux|api|route|fastify)\.(get|post|put|patch|delete|all|Handle|HandleFunc|GET|POST|PUT|DELETE|PATCH)\(\s*['\"`]([^'\"`]+)")
TEST_NAME = re.compile(r"^(it|test|describe)\(")


def status_of(text: str) -> int | None:
    if not STATUS_CONTEXT.search(text):
        return None
    match = re.search(r"\b([45]\d\d)\b", text)
    if match:
        return int(match.group(1))
    for name, value in GO_STATUS.items():
        if f"http.{name}" in text:
            return value
    for name, value in NAMED_STATUS.items():
        if re.search(rf"\b(HttpStatus|StatusCodes|HttpStatusCode|Status)\.{name}\b", text) or re.search(rf"\b{name}(Exception|Error|Result)?\(", text):
            return value
    return None


def import_map(context_text: str) -> dict[str, str]:
    """Local binding -> imported module, from the stored 'File imports' context."""
    mapping: dict[str, str] = {}
    block = context_text.split("File imports:\n", 1)[1] if "File imports:\n" in context_text else ""
    for raw in block.splitlines():
        line = raw.strip()
        quoted = re.findall(r"""['"]([^'"]+)['"]""", line)
        if line.startswith(("import ", "export ")) and " from " in line and quoted:
            module = quoted[-1]
            names = re.findall(r"[A-Za-z_$][\w$]*", line.split(" from ")[0].replace("import", " ").replace("type ", " "))
            for name in names:
                if name not in {"as", "default", "export"}:
                    mapping[name] = module
            mapping[module] = module
        elif "require(" in line and quoted:
            module = quoted[0]
            left = line.split("=")[0]
            for name in re.findall(r"[A-Za-z_$][\w$]*", left.replace("const", " ").replace("let", " ").replace("var", " ")):
                mapping[name] = module
            mapping[module] = module
        elif line.startswith("import") and quoted:  # Go: import "x" / import ( a "x" ... )
            for alias, path in re.findall(r'(?:(\w+)\s+)?"([^"]+)"', line):
                mapping[alias or path.rstrip("/").rsplit("/", 1)[-1].split(".")[0].replace("-", "")] = path
        else:
            dotted = re.match(r"(?:import|using|use)\s+(?:static\s+)?([\w.:\\{}, *]+)", line)
            if dotted:
                path = dotted.group(1).rstrip(";").replace("::", ".").replace("\\", ".")
                base = path.split("{")[0].rstrip(".")
                mapping[base.rsplit(".", 1)[-1]] = base
                for name in re.findall(r"\{([^}]*)\}", path):
                    for part in name.split(","):
                        mapping[part.strip()] = f"{base}.{part.strip()}"
    # Struct/class fields typed with an imported package: `RDB *redis.Client` -> RDB uses go-redis.
    fields = re.search(r"Type fields: (.*)", context_text)
    for pair in (fields.group(1).split(", ") if fields and fields.group(1) else []):
        name, _, package = pair.partition("=")
        target = next((module for alias, module in mapping.items()
                       if alias == package or module.rstrip("/").rsplit("/", 1)[-1].split(".")[0] == package
                       or module.endswith("/" + package) or f"/{package}/" in module), None)
        if target is None and package[:1].isupper():
            target = mapping.get(package)
        if name and target:
            mapping.setdefault(name, target)
    # Go modules imported as `github.com/redis/go-redis/v9` are referenced as `redis.`
    for alias, module in list(mapping.items()):
        if re.fullmatch(r"v\d+", alias):
            mapping.setdefault(module.rstrip("/").rsplit("/", 2)[-2].removeprefix("go-"), module)
    return mapping


# Server-side response helpers in HTTP packages are not outbound HTTP calls.
RESPONSE_HELPERS = re.compile(r"^(http\.(Error|NotFound|Redirect|HandlerFunc|Handle|HandleFunc|ListenAndServe|StripPrefix|FileServer|ServeFile|ServeContent|NewServeMux|Status\w*)|w\.\w+|res\.\w+|response\.\w+|ctx\.(JSON|String|Status)\w*)$")


def module_resource(module: str) -> str | None:
    for pattern, resource in MODULE_RESOURCES:
        if re.match(pattern, module):
            return resource
    return None


def call_resources(name: str, imports: dict[str, str]) -> set[str]:
    parts = re.split(r"[.:]+", re.sub(r"\([^()]*\)", "", name).replace("?.", ".").replace("->", "."))
    root = re.sub(r"\(.*$", "", parts[0]).removeprefix("this.").removeprefix("self.").strip("$")
    # Receiver/field chains: this.cache.get, l.RDB.Incr, s.db.QueryRow -> the field name.
    if len(parts) > 2 and (root in {"this", "self"} or (len(root) <= 2 and root.islower())):
        root = parts[1]
    method = parts[-1] if parts else ""
    found = set()
    if root in imports and not RESPONSE_HELPERS.match(name):
        resource = module_resource(imports[root])
        if resource:
            found.add(resource)
    if name in GLOBAL_CALL_RESOURCES:
        found.add(GLOBAL_CALL_RESOURCES[name])
    if len(parts) >= 2 and not RESPONSE_HELPERS.match(name):
        for pattern, resource in RECEIVER_RESOURCES:
            if re.match(pattern, root):
                if resource == "sql" and method not in DB_VERBS:
                    continue
                if resource == "redis" and method not in REDIS_VERBS and root == "cache":
                    continue
                found.add(resource)
    return found


PARAM_TYPES = (
    (r"\b(\w+)\s+\*?(?:sql\.DB|sql\.Tx|pgx\w*\.\w+|pgxpool\.Pool|gorm\.DB|sqlx\.DB)\b", "sql"),
    (r"\b(\w+)\s+\*?redis\.(?:Client|ClusterClient|UniversalClient)\b", "redis"),
    (r"\b(\w+)\s+\*?http\.Client\b", "http"),
    (r"\b(?:DataSource|Connection|JdbcTemplate|EntityManager|PreparedStatement|NamedParameterJdbcTemplate)\s+(\w+)", "sql"),
    (r"\b(?:RedisTemplate|StringRedisTemplate|Jedis|JedisPool|IDatabase|ConnectionMultiplexer)(?:<[^>]*>)?\s+(\w+)", "redis"),
    (r"\b(?:RestTemplate|WebClient|HttpClient|OkHttpClient)\s+(\w+)", "http"),
    (r"\b(\w+)\s*:\s*(?:Pool|PoolClient|Client|PrismaClient|Knex|Sequelize|DataSource)\b", "sql"),
    (r"\b(\w+)\s*:\s*(?:Redis|RedisClientType|Cluster)\b", "redis"),
)
SQL_TYPED_VERBS = DB_VERBS | {"PingContext", "Ping", "BeginTx", "Begin", "Prepare", "PrepareContext", "getConnection",
                              "prepareStatement", "executeQuery", "executeUpdate", "queryForObject", "queryForList",
                              "update", "persist", "merge", "createQuery"}


def typed_bindings(source: str, context_text: str) -> dict[str, str]:
    found = {}
    for pattern, resource in PARAM_TYPES:
        for name in re.findall(pattern, source):
            found[name] = resource
    fields = re.search(r"Type fields: (.*)", context_text)
    for pair in (fields.group(1).split(", ") if fields and fields.group(1) else []):
        name, _, type_name = pair.partition("=")
        if re.match(r"(DataSource|JdbcTemplate|EntityManager|Connection)$", type_name):
            found[name] = "sql"
        if re.match(r"(RedisTemplate|StringRedisTemplate|Jedis\w*)$", type_name):
            found[name] = "redis"
    return found


def xray_source(source: str, start_line: int, context_text: str, language: str) -> dict:
    spec = BY_ID.get(language)
    imports = import_map(context_text)
    typed = typed_bindings(source, context_text)
    file_stores = {module_resource(module) for module in imports.values()} & {"postgresql", "sqlite", "mongodb"}
    if re.search(r"jdbc:postgresql|lib/pq|jackc/pgx|org\.postgresql|Npgsql", context_text + source):
        file_stores.add("postgresql")
    lines = source.splitlines()
    calls, raises, handlers, guards, returns, timeouts, retries, logs, sql = [], [], [], [], [], [], [], [], []
    evidence: dict[str, dict] = {}
    complexity = 1
    handler_ranges: list[tuple[int, int, dict]] = []

    def add(resource: str, line: int, kind: str) -> None:
        entry = evidence.setdefault(resource, {"lines": set(), "evidence": set()})
        entry["lines"].add(line)
        entry["evidence"].add(kind)

    def detail_of(text: str) -> str:
        match = re.search(r"""['"`]([^'"`]{2,})['"`]""", text)
        return match.group(1)[:160] if match else ""

    parser = parser_for(spec) if spec is not None and spec.grammar is not None else None
    if parser is not None:
        data = source.encode("utf-8")
        tree = parser.parse(data)
        offset = start_line - 1
        top = None
        stack = [tree.root_node]
        while stack:
            node = stack.pop()
            kind = node.type
            if kind in spec.functions:
                if top is None:
                    top = node.id
                elif node.id != top and binding_name(node, data) is not None and node.end_point[0] - node.start_point[0] >= 2:
                    continue  # a named nested function is indexed (and X-rayed) on its own
            line = node.start_point[0] + 1 + offset
            if kind in spec.catches:
                parameter = node.child_by_field_name("parameter") or next(
                    (child for child in node.named_children
                     if "parameter" in child.type or child.type in {"exceptions", "catch_declaration", "exception_variable"}), None)
                caught = text_of(parameter, data, 80) if parameter is not None else "any error"
                body = text_of(node, data, 500)
                broad = parameter is None or bool(re.search(r"(^|\W)(Exception|Throwable|Error|StandardError|\w)$", caught.split(":")[-1].strip()))
                if re.search(r"\b(throw|raise|rethrow|panic)\b", body):
                    status = status_of(body)
                    action, detail = ("converts", f"HTTP {status}: {detail_of(body)}") if status else ("reraises", "re-throws or wraps the error")
                elif re.search(r"\breturn\b", body):
                    status = status_of(body)
                    action, detail = ("converts", f"HTTP {status}: {detail_of(body)}") if status else ("fallback", "returns a fallback result")
                elif re.search(r"\b(log|logger|console\.(error|warn)|Log\.|slog|print)", body):
                    action, detail = "logs", "logs the error and continues"
                elif len(re.sub(r"\s", "", body)) < 30:
                    action, detail = "swallows", "ignores the error and continues"
                else:
                    action, detail = "handles", "handles the error and continues"
                info = {"line": line, "catches": [caught], "resources": [], "broad": broad, "action": action, "detail": detail}
                handlers.append(info)
                complexity += 1
                guarded = node.parent
                if guarded is not None:
                    handler_ranges.append((guarded.start_point[0] + 1 + offset, node.start_point[0] + offset, info))
            elif kind in spec.calls:
                name = call_target(node, data)
                text = text_of(node, data, 300)
                found = call_resources(name, imports)
                receiver = [part for part in re.split(r"[.:]+", re.sub(r"\([^()]*\)", "", name)) if part]
                for index, part in enumerate(receiver[:-1]):
                    kind_of = typed.get(part.strip("$"))
                    method = receiver[index + 1]
                    if kind_of == "sql" and method in SQL_TYPED_VERBS:
                        found.add("sql")
                    elif kind_of and kind_of != "sql":
                        found.add(kind_of)
                if "sql" in found and file_stores:
                    found = (found - {"sql"}) | file_stores
                calls.append({"name": name, "line": line, "resources": sorted(found), "guarded_by": [],
                              "has_timeout": bool(re.search(r"\b(timeout|Timeout|deadline|WithTimeout|signal|requestTimeout)\b", text)),
                              "in_handler": False})
                for resource in found:
                    add(resource, line, "call")
                if re.match(r"(console|log|logger|Log|fmt\.Print|slog|this\.logger)\b", name) and not name.endswith(("Sprintf", "Errorf")):
                    logs.append({"line": line, "level": name.rsplit(".", 1)[-1], "text": text[:140]})
                if language == "ruby" and name in RUBY_RAISE:
                    raises.append({"line": line, "text": text, "status": status_of(text), "detail": detail_of(text),
                                   "in_handler": False, "when": ""})
                if language == "go" and re.match(r"(errors\.New|fmt\.Errorf)$", name):
                    raises.append({"line": line, "text": name + "(...)", "status": None, "detail": detail_of(text),
                                   "in_handler": False, "when": "returned as an error value"})
            elif kind in spec.raises:
                text = re.sub(r"^(throw|raise)\s+", "", text_of(node, data, 200)).rstrip(";")
                raises.append({"line": line, "text": text, "status": status_of(text if "Http" not in text else "HttpException " + text),
                               "detail": detail_of(text), "in_handler": False, "when": ""})
            elif kind in spec.guards:
                condition = node.child_by_field_name("condition") or node.child_by_field_name("value")
                guards.append({"line": line, "text": text_of(condition if condition is not None else node, data, 120)})
                complexity += 1
            elif kind in spec.returns:
                text = re.sub(r"^return\s*", "", text_of(node, data, 160)).rstrip(";")
                returns.append({"line": line, "text": text or "nothing"})
            elif kind in {"binary_expression", "logical_expression"}:
                operator = node.child_by_field_name("operator")
                if operator is not None and text_of(operator, data, 4) in {"&&", "||", "and", "or", "??"}:
                    complexity += 1
            stack.extend(reversed(node.named_children))
    # Line scan for things grammars express in too many ways.
    for index, line in enumerate(lines, start=start_line):
        status = status_of(line)
        if status and status >= 400 and not any(item["line"] == index and item["status"] for item in raises):
            existing = next((item for item in raises if item["line"] == index), None)
            if existing is not None:
                existing["status"] = status
            else:
                raises.append({"line": index, "text": line.strip()[:160].rstrip(";"), "status": status,
                               "detail": detail_of(line), "in_handler": False, "when": "returned as an HTTP error response"})
        for match in SQL_LITERAL.finditer(line):
            info = sql_info(match.group(1))
            if info:
                sql.append({"line": index, **info})
        if re.search(r"\b(retry|retries|backoff|maxAttempts|attempt)\b", line, re.I) and re.search(r"\b(for|while|loop|retry\(|Retry)", line):
            retries.append({"line": index, "text": line.strip()[:100]})
        if re.search(r"\btimeout\s*[:=]\s*\d|context\.WithTimeout|AbortSignal\.timeout|\.timeout\(", line, re.I):
            timeouts.append({"line": index, "call": "timeout", "value": line.strip()[:60]})
    if sql:
        stores = sorted(file_stores) or [resource for resource in evidence if resource in {"postgresql", "sqlite"}] or ["sql"]
        for store in stores:
            for statement in sql:
                add(store, statement["line"], "sql")
    if "sql" in evidence and (file_stores or set(evidence) & {"postgresql", "sqlite"}):
        evidence.pop("sql")
    for call in calls:
        call["guarded_by"] = [info["line"] for begin, end, info in handler_ranges if begin <= call["line"] <= end]
    for info in handlers:
        info["resources"] = sorted({resource for call in calls if info["line"] in call["guarded_by"] for resource in call["resources"]})
    raw_lines = "\n".join(lines[:8])
    entry_points = []
    for match in ROUTE_DECORATOR.finditer(raw_lines):
        verb = re.sub(r"(Mapping|Http)", "", match.group(1)).upper().replace("REQUEST", "ANY").replace("ROUTE", "ANY")
        entry_points.append({"kind": "http", "label": f"HTTP {verb} {match.group(2) or ''}".strip()})
    route = ROUTE_CALL.search(raw_lines)
    if route:
        verb = route.group(2).upper().replace("HANDLEFUNC", "ANY").replace("HANDLE", "ANY")
        entry_points.append({"kind": "http", "label": f"HTTP {verb} {route.group(3)}"})
    header = lines[0] if lines else ""
    if re.search(r"\bfunc main\(\)|\bpublic static void main\(|\bfn main\(\)|\bstatic (async )?(void|Task|int) Main\(|\bint main\(", raw_lines):
        entry_points.append({"kind": "cli", "label": "Program entry point"})
    if re.search(r"@(KafkaListener|RabbitListener|EventListener|SqsListener|Scheduled|Cron)\b", raw_lines):
        entry_points.append({"kind": "event", "label": "Event/scheduled handler"})
    marks: dict[int, list[dict]] = {}

    def mark(line: int, kind: str, label: str, resource: str | None = None) -> None:
        marks.setdefault(line, []).append({"kind": kind, "label": label, **({"resource": resource} if resource else {})})

    for call in calls:
        for resource in call["resources"]:
            mark(call["line"], "io", f"{resource}: {call['name']}()", resource)
    for item in sql:
        mark(item["line"], "sql", f"SQL {item['operation']} {', '.join(item['tables'])}".strip())
    for item in raises:
        mark(item["line"], "raise", ("HTTP " + str(item["status"]) + " " if item["status"] else "") + item["text"][:80])
    for item in handlers:
        mark(item["line"], "handler", f"catch {', '.join(item['catches'])}: {item['detail']}")
    for item in guards:
        mark(item["line"], "guard", item["text"])
    for item in returns:
        mark(item["line"], "return", "return " + item["text"][:80])
    for item in timeouts:
        mark(item["line"], "timeout", item["value"])
    for item in retries:
        mark(item["line"], "retry", item["text"])
    for item in logs:
        mark(item["line"], "log", f"log {item['level']}")
    local_classes = {}
    for match in re.finditer(r"\b(?:const|let|var|val)?\s*(\w+)\s*:?=\s*new\s+([A-Z]\w*)", source):
        local_classes[match.group(1)] = match.group(2)
    return {
        "signature": header.strip()[:300], "name": header.strip()[:60],
        "is_async": bool(re.search(r"\basync\b|\bsuspend\b", header)),
        "decorators": [{"line": start_line + i, "text": row.strip()} for i, row in enumerate(lines[:4]) if row.strip().startswith("@")],
        "params": [], "docstring": "", "complexity": complexity,
        "resources": {resource: {"lines": sorted(entry["lines"]), "evidence": sorted(entry["evidence"])}
                      for resource, entry in sorted(evidence.items())},
        "calls": calls, "sql": sql, "raises": raises, "handlers": handlers, "guards": guards, "returns": returns,
        "timeouts": timeouts, "retries": retries, "scheduled": [], "unused_injections": [], "logs": logs, "nested": [],
        "unguarded_io": [{"line": c["line"], "call": c["name"], "resources": c["resources"]}
                         for c in calls if c["resources"] and not c["guarded_by"]],
        "entry_points": entry_points, "param_classes": {}, "local_classes": local_classes, "imports": imports,
        "identifiers": sorted(set(re.findall(r"[A-Za-z_]\w+", source)))[:400],
        "marks": {str(line): items for line, items in sorted(marks.items())},
        "language": language,
    }
