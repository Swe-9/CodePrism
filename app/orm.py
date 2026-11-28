"""ORM, task-queue and dependency-injection wiring that a plain call graph cannot see.

Real services rarely write SQL strings or call their own auth: they use an ORM (SQLAlchemy, SQLModel,
Django), enqueue background tasks (Celery ``.delay()``), and let the framework inject dependencies
(FastAPI ``Depends(get_db)``). These helpers read the indexed snapshot statically (nothing is imported
or executed) so the map and impact analysis can follow those paths:

- ``orm_tables``: model class -> table (``__tablename__``, ``Table("x")``, Django models)
- ``orm_table_uses``: which models/tables a function touches, with lines and a best-guess operation
- ``module_instances``: ``user_crud = CRUDBase(model=User)`` so ``user_crud.create`` resolves to the class
- ``crud_models``: ``CRUDBase(model=models.User)`` so CRUD methods know which table they act on
- ``injected_dependencies``: ``Depends(fn)`` / ``Security(fn)`` / ``Provide[...]`` edges
- ``database_engine``: the concrete engine behind an ORM (PostgreSQL, MySQL, SQLite) from URLs/config
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

ENQUEUE_METHODS = {"delay", "apply_async", "send", "send_with_options", "enqueue", "s", "si", "kiq"}
_BINDING = re.compile(r"^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*([A-Z]\w*(?:\.[A-Z]\w*)*)\s*(?:\[[^\]\n]*\])?\(", re.M)
_CRUD_MODEL = re.compile(r"^\s*([A-Za-z_]\w*)\s*=\s*[A-Z]\w*\s*(?:\[[^\]\n]*\])?\(\s*(?:model\s*=\s*)?(?:\w+\.)?([A-Z]\w*)\s*[,)]", re.M)
_TABLENAME = re.compile(r"__tablename__\s*=\s*['\"]([A-Za-z_]\w*)['\"]")
_TABLE_CALL = re.compile(r"\bTable\(\s*['\"]([A-Za-z_]\w*)['\"]")
_INJECT = re.compile(r"\b(?:Depends|Security|Provide|Inject)\s*[\(\[]\s*([A-Za-z_][\w.]*)")
SKIP_DIRS = {"node_modules", "venv", ".venv", "env", "site-packages", "migrations", "alembic", "tests", "test",
             "__pycache__", "dist", "build"}
ORM_OPS = {
    "query": "SELECT", "get": "SELECT", "filter": "SELECT", "filter_by": "SELECT", "all": "SELECT", "first": "SELECT",
    "one": "SELECT", "select": "SELECT", "scalars": "SELECT", "scalar": "SELECT", "execute": "SELECT",
    "objects": "SELECT", "count": "SELECT", "exists": "SELECT",
    "add": "INSERT", "add_all": "INSERT", "create": "INSERT", "bulk_create": "INSERT", "insert": "INSERT",
    "get_or_create": "INSERT", "save": "UPDATE", "update": "UPDATE", "merge": "UPDATE", "bulk_update": "UPDATE",
    "update_or_create": "UPDATE", "delete": "DELETE", "remove": "DELETE",
}
# Methods of a session/connection that hit the database (used to tell real DB work from passing `db` along).
SESSION_METHODS = {"query", "execute", "add", "add_all", "commit", "flush", "refresh", "delete", "merge", "get",
                   "scalars", "scalar", "begin", "rollback", "bulk_save_objects"}


def _bindings_block(context_text: str) -> str:
    block = context_text.split("Module bindings (static, not executed):\n", 1)
    return block[1].split("\nEnclosing class:", 1)[0] if len(block) == 2 else ""


def module_instances(context_text: str) -> dict[str, str]:
    """`user_crud = CRUDBase(model=User)` in the module bindings -> {"user_crud": "CRUDBase"}."""
    return dict(_BINDING.findall(_bindings_block(context_text)))


def crud_models(context_text: str) -> dict[str, str]:
    """`user_crud = CRUDBase(model=models.User)` -> {"user_crud": "User"} (the model it is bound to)."""
    return {name: model for name, model in _CRUD_MODEL.findall(_bindings_block(context_text))}


# Non-function files that analysis reads. They are stored with the repository so analysis works where the
# snapshot folder does not persist (serverless deployments), and read from disk when it does.
CONFIG_NAMES = (".env.example", ".env.sample", "docker-compose.yml", "docker-compose.yaml", "compose.yml",
                "compose.yaml", "requirements.txt", "pyproject.toml", "Pipfile", "alembic.ini", "settings.py")
MAX_ANALYSIS_FILE_BYTES = 300_000


def _is_model_file(text: str) -> bool:
    return "__tablename__" in text or "Model)" in text or "Table(" in text


def analysis_files(repo_root: str | Path | None) -> dict[str, str]:
    """{relative path: text} for the files ORM/engine detection needs: Python files that define models
    or tables, and well-known config/dependency files (top level or one folder down)."""
    files: dict[str, str] = {}
    root = Path(repo_root) if repo_root else None
    if root is None or not root.is_dir():
        return files
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part.startswith(".") or part in SKIP_DIRS for part in relative.parts[:-1]):
            continue
        try:
            if path.stat().st_size >= 400_000:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _is_model_file(text):
            files[relative.as_posix()] = text[:MAX_ANALYSIS_FILE_BYTES]
    for name in CONFIG_NAMES:
        for path in [*root.glob(name), *list(root.glob(f"*/{name}"))[:3]]:
            try:
                files[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                pass
    return files


def orm_tables(source: str | Path | dict[str, str] | None) -> dict[str, str]:
    """ORM model class (or Table variable) -> table name.

    ``source`` is a snapshot folder, or the stored ``{path: text}`` files when the folder is gone.
    Model classes are not indexed units (only functions are), so this reads whole files.
    """
    mapping: dict[str, str] = {}
    files = source if isinstance(source, dict) else analysis_files(source)
    for path_name, text in sorted(files.items()):
        if not path_name.endswith(".py") or not _is_model_file(text):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        django = "django" in text
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                body = ast.get_source_segment(text, node) or ""
                match = _TABLENAME.search(body)
                if match:
                    mapping[node.name] = match.group(1)
                elif django and any(ast.unparse(base) in {"Model", "models.Model"} for base in node.bases):
                    meta = re.search(r"db_table\s*=\s*['\"](\w+)['\"]", body)
                    mapping[node.name] = meta.group(1) if meta else node.name.lower()
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                match = _TABLE_CALL.search(ast.get_source_segment(text, node.value) or "")
                if match:
                    mapping[node.targets[0].id] = match.group(1)
    return mapping


def orm_table_uses(source: str, start_line: int, model_tables: dict[str, str]) -> dict[str, dict]:
    """Which ORM models (hence tables) a function touches: `db.query(User)`, `select(User)`,
    `User.objects.filter(...)`, `models.User.email == x`, `User(...)`. Imports, the signature line,
    decorators, comments and type hints are ignored."""
    found: dict[str, dict] = {}
    if not model_tables:
        return found
    names = "|".join(re.escape(name) for name in sorted(model_tables, key=len, reverse=True))
    # Case-sensitive on purpose: `Invitation` is the model, `invitation` is a variable, and words inside
    # string literals ("Invitation to Join ...") are not model uses.
    use = re.compile(rf"(?<![\w.])(?:models\.)?({names})\b")
    string_literal = re.compile(r"(?:[rbfu]{0,2})(\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*')", re.I)
    for offset, line in enumerate(source.splitlines()):
        code = string_literal.sub('""', re.sub(r"#.*$", "", line))
        if re.match(r"\s*(from\s+\S+\s+)?import\b|\s*(async\s+)?def\b|\s*@|\s*class\b", code):
            continue
        code = re.sub(r"(:\s*|->\s*)(?:List|Optional|Type|list|dict|Sequence)?\[?[A-Z]\w*\]?(?=\s*[,)=]|\s*$)", " ", code)
        for match in use.finditer(code):
            table = model_tables[match.group(1)]
            context = code[max(0, match.start() - 40):match.end() + 40]
            op = "SELECT"
            for verb, mapped in ORM_OPS.items():
                if re.search(rf"\.{verb}\(|\b{verb}\(", context):
                    op = mapped
                    if mapped != "SELECT":
                        break
            if re.match(r"\s*\(", code[match.end():]) and not re.search(r"\.(?:query|select|filter)\($|\(\s*$", code[:match.start()]):
                op = "INSERT"  # constructing a model instance
            entry = found.setdefault(table, {"lines": [], "ops": []})
            if start_line + offset not in entry["lines"]:
                entry["lines"].append(start_line + offset)
            if op not in entry["ops"]:
                entry["ops"].append(op)
    return found


def injected_dependencies(source: str) -> list[tuple[str, int]]:
    """`db: Session = Depends(get_db)` / `Security(get_user, scopes=[...])` / `Provide[Container.x]` ->
    [(name, line offset)]. Framework-injected callables run on every request to that handler."""
    out = []
    for offset, line in enumerate(source.splitlines()):
        for match in _INJECT.finditer(line):
            out.append((match.group(1), offset))
    return out


BROKER_URL = re.compile(r"\b(redis|rediss|amqp|amqps|sqs|kafka)://", re.I)
BROKER_RESOURCE = {"redis": "redis", "rediss": "redis", "kafka": "kafka"}


def task_broker(context_text: str, source: str = "") -> str | None:
    """Broker behind a task queue module: `broker_url = "redis://..."`, `Celery(broker="redis://...")`."""
    match = BROKER_URL.search(_bindings_block(context_text) + "\n" + source)
    return BROKER_RESOURCE.get(match.group(1).lower()) if match else None


def database_engine(source: str | Path | dict[str, str] | None, texts: list[str]) -> str | None:
    """The concrete engine behind an ORM, from connection URLs, drivers and compose services."""
    haystack = "\n".join(texts)
    files = source if isinstance(source, dict) else analysis_files(source)
    for path_name, text in sorted(files.items()):
        if Path(path_name).name in CONFIG_NAMES:
            haystack += "\n" + text[:20000]
    votes = Counter({
        "postgresql": len(re.findall(r"postgres(?:ql)?(?:\+\w+)?://|\bpsycopg|\basyncpg\b|image:\s*['\"]?postgres", haystack, re.I)),
        "mysql": len(re.findall(r"mysql(?:\+\w+)?://|\bpymysql\b|\bmysqlclient\b|image:\s*['\"]?(?:mysql|mariadb)", haystack, re.I)),
        "sqlite": len(re.findall(r"sqlite(?:\+\w+)?:///|\baiosqlite\b", haystack, re.I)),
    })
    best, count = votes.most_common(1)[0]
    return best if count and count > sum(votes.values()) - count else None
