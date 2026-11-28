"""Safe Python AST indexing: read text, never import or execute a repository.

Keeps the exact decoded source lines (decorators, indentation and newlines).
Nested functions and methods are distinct records. A parse/limit failure aborts
an ingestion rather than replacing a good database snapshot with partial data.
"""

import ast
import io
import json
import os
import tokenize
from collections import Counter
from pathlib import Path

from app.languages import ParseLimit as LanguageParseLimit
from app.languages import is_supported, language_for, parse_source, skip_reason
from app.models import PARSER_VERSION, CodeUnit, FunctionFacts, ParsedRepository, sha256_text
from app.settings import Settings

IGNORED_DIRECTORIES = {
    "__pycache__", "node_modules", "venv", "env", "dist", "build", "vendor",
    "site-packages", "coverage", "target", "bin", "obj", "out", "Pods", "bower_components",
}


class ParseError(ValueError):
    pass


def short(node: ast.AST | None, limit: int = 180) -> str:
    if node is None:
        return "None"
    text = " ".join(ast.unparse(node).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return short(node, 80)


def unique(items: list[str], limit: int = 24) -> list[str]:
    return list(dict.fromkeys(items))[:limit]


def exception_description(node: ast.AST | None) -> str:
    if node is None:
        return "re-raises the current exception"
    if not isinstance(node, ast.Call):
        return short(node)
    name = call_name(node.func)
    keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
    status = keywords.get("status_code")
    if status is not None:
        description = f"{name} with HTTP status {short(status)}"
        if "detail" in keywords:
            description += f" ({short(keywords['detail'], 120)})"
        return description
    arguments = ", ".join(short(arg, 80) for arg in node.args)
    return f"{name}({arguments})"


class FactsVisitor(ast.NodeVisitor):
    def __init__(self):
        self.calls: list[str] = []
        self.returns: list[str] = []
        self.raises: list[str] = []
        self.catches: list[str] = []
        self.guards: list[str] = []
        self.imports: list[str] = []

    # Do not attribute a nested function/class's behavior to its parent function.
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        pass

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        pass

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        pass

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(call_name(node.func))
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        self.returns.append(short(node.value))
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        self.raises.append(exception_description(node.exc))
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self.catches.append(short(node.type) if node.type else "any exception (bare except)")
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self.guards.append(short(node.test, 120))
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        self.imports.append(short(node, 300))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.imports.append(short(node, 300))


def module_imports(tree: ast.Module) -> list[str]:
    visitor = FactsVisitor()
    for node in tree.body:
        visitor.visit(node)
    return unique(visitor.imports)


class UnitVisitor(ast.NodeVisitor):
    def __init__(self, text: str, tree: ast.Module, file_path: str, max_chars: int):
        self.text = text
        self.lines = text.splitlines(keepends=True)
        self.file_path = file_path
        self.max_chars = max_chars
        self.scope: list[str] = []
        self.class_context: list[str] = []
        self.counts: Counter[str] = Counter()
        self.units: list[CodeUnit] = []
        self.imports = module_imports(tree)
        bindings = [short(node, 350) for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))]
        self.module_context = "\n".join([
            f"Parser: {PARSER_VERSION}",
            "Module docstring: " + (ast.get_docstring(tree) or "")[:1200],
            "Module imports:\n" + "\n".join(self.imports),
            "Module bindings (static, not executed):\n" + "\n".join(bindings[:20]),
        ])[:6500]

    def source_lines(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int, str]:
        start = min([node.lineno] + [decorator.lineno for decorator in node.decorator_list])
        end = node.end_lineno or node.lineno
        return start, end, "".join(self.lines[start - 1 : end])

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        name = ".".join([*self.scope, node.name])
        bindings = [short(child, 250) for child in node.body if isinstance(child, (ast.Assign, ast.AnnAssign))]
        initializers = [self.source_lines(child)[2][:1800] for child in node.body
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == "__init__"]
        context = "\n".join([
            f"Enclosing class: {name}; bases: " + ", ".join(short(base) for base in node.bases),
            "Class bindings: " + "; ".join(bindings[:10]),
            "Initializer (context only):\n" + "\n".join(initializers),
        ])
        self.scope.append(node.name)
        self.class_context.append(context)
        for child in node.body:
            self.visit(child)
        self.class_context.pop()
        self.scope.pop()

    def function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qualname = ".".join([*self.scope, node.name])
        occurrence = self.counts[qualname]
        self.counts[qualname] += 1
        start, end, source = self.source_lines(node)
        if len(source) > self.max_chars:
            raise ParseError(f"{self.file_path}:{start} {qualname}: exceeds MAX_FUNCTION_CHARS.")
        facts = FactsVisitor()
        for child in node.body:
            facts.visit(child)
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        signature = f"{prefix} {node.name}({ast.unparse(node.args)})"
        if node.returns is not None:
            signature += f" -> {short(node.returns)}"
        context = "\n".join([self.module_context, *self.class_context])[:8500]
        # Logical identity does not change merely because preceding lines were added.
        unit_key = sha256_text(json.dumps([self.file_path, qualname, occurrence]))
        self.units.append(CodeUnit(
            unit_key=unit_key, file_path=self.file_path, qualname=qualname,
            start_line=start, end_line=end, source_code=source,
            source_sha256=sha256_text(source), context_text=context,
            context_sha256=sha256_text(context),
            facts=FunctionFacts(
                signature=signature, docstring=(ast.get_docstring(node) or "")[:1400],
                calls=unique(facts.calls), imports=unique([*self.imports, *facts.imports]),
                returns=unique(facts.returns, 8), raises=unique(facts.raises, 16),
                catches=unique(facts.catches, 12), guards=unique(facts.guards, 8),
            ),
        ))
        self.scope.extend([node.name, "<locals>"])
        for child in node.body:
            self.visit(child)
        del self.scope[-2:]

    visit_FunctionDef = function
    visit_AsyncFunctionDef = function


def parse_python(text: str, file_path: str, max_chars: int = 60_000) -> list[CodeUnit]:
    try:
        tree = ast.parse(text, filename=file_path)
        visitor = UnitVisitor(text, tree, file_path, max_chars)
        visitor.visit(tree)
        return visitor.units
    except (SyntaxError, RecursionError) as exc:
        line = getattr(exc, "lineno", "?")
        raise ParseError(f"Cannot parse {file_path}:{line}: {type(exc).__name__}.") from exc


def parse_file(text: str, relative: str, max_chars: int = 60_000) -> list[CodeUnit]:
    """Python via ``ast`` (exact), every other supported language via tree-sitter/chunks."""
    if relative.endswith(".py"):
        return parse_python(text, relative, max_chars)
    try:
        return parse_source(text, relative, max_chars)
    except LanguageParseLimit as exc:
        raise ParseError(str(exc)) from exc
    except RecursionError as exc:
        raise ParseError(f"Cannot parse {relative}: nesting too deep.") from exc


def parse_repository(folder: str | Path, settings: Settings | None = None) -> ParsedRepository:
    settings = settings or Settings()
    requested = Path(folder).expanduser()
    if requested.is_symlink():
        raise ParseError("Repository root must not be a symbolic link.")
    root = requested.resolve()
    if not root.is_dir():
        raise ParseError(f"Repository folder does not exist: {root}")
    units: list[CodeUnit] = []
    unsupported: list[str] = []
    empty: list[str] = []
    issues: list[str] = []
    languages: dict[str, int] = {}
    skipped: list[str] = []
    python_files = ignored = visited_files = 0

    def walk_error(exc: OSError) -> None:
        issues.append(f"Cannot read repository directory: {exc.filename}")

    for directory, directories, filenames in os.walk(root, followlinks=False, onerror=walk_error):
        directories[:] = sorted(name for name in directories
                                if not name.startswith(".") and name not in IGNORED_DIRECTORIES
                                and not (Path(directory) / name).is_symlink())
        for filename in sorted(filenames):
            path = Path(directory) / filename
            relative = path.relative_to(root).as_posix()
            if filename.startswith(".") or path.is_symlink():
                ignored += 1
                continue
            visited_files += 1
            if visited_files > settings.max_repository_files:
                raise ParseError("Repository exceeds MAX_REPOSITORY_FILES; choose a smaller folder.")
            if not is_supported(relative):
                unsupported.append(relative)
                continue
            try:
                # Limit the read, not merely stat(): a file may grow between those calls.
                with path.open("rb") as stream:
                    data = stream.read(settings.max_source_file_bytes + 1)
                if len(data) > settings.max_source_file_bytes:
                    raise ParseError(f"{relative} exceeds MAX_SOURCE_FILE_BYTES.")
                if relative.endswith(".py"):
                    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
                    text = data.decode(encoding)
                else:
                    if b"\x00" in data[:8192]:
                        unsupported.append(relative)  # binary file with a text-like extension
                        continue
                    text = data.decode("utf-8-sig", errors="replace")
                reason = skip_reason(relative, text)
                if reason:
                    skipped.append(f"{relative}: {reason}")
                    continue
                parsed = parse_file(text, relative, settings.max_function_chars)
                python_files += 1
                language = language_for(relative) or "text"
                languages[language] = languages.get(language, 0) + 1
                units.extend(parsed)
                if not parsed:
                    empty.append(relative)
            except (OSError, UnicodeError, SyntaxError, ParseError) as exc:
                issues.append(str(exc))
            if len(units) > settings.max_repository_units:
                raise ParseError("Repository exceeds MAX_REPOSITORY_UNITS; choose a smaller folder.")
    if issues:
        raise ParseError("Ingestion aborted; no code snapshot was changed:\n" + "\n".join(issues[:20]))
    if not units:
        raise ParseError("No indexable code or documents were found in that folder.")
    return ParsedRepository(
        root_path=str(root), units=units, python_files=python_files, ignored_files=ignored,
        unsupported_files=unsupported, files_without_functions=empty,
        languages=dict(sorted(languages.items(), key=lambda item: -item[1])),
        skipped_files=skipped,
    )
