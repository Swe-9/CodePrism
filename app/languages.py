"""Multi-language indexing: tree-sitter function extraction plus line-chunk fallback.

Python keeps its precise ``ast`` path (``app.parsing``). For other languages, a tree-sitter
grammar (bundled wheels, no downloads at runtime) finds every function, method,
constructor and named closure. Each one becomes one code unit with exact source lines and
a qualified name. Files whose language has no grammar (Markdown, YAML, SQL, shell,
Dockerfile, Terraform...) and code outside any function (top-level scripts, config) are
indexed as bounded, line-aligned chunks. Nothing is executed or imported.

Facts are static and best effort: calls, raise/throw, catch/rescue, guards, returns and
file-level imports. They feed the same three-perspective annotation and X-ray pipeline.
"""

from __future__ import annotations

import importlib
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from app.models import CodeUnit, FunctionFacts, sha256_text

LANGUAGES_VERSION = "multi-language-v1"
CHUNK_LINES = 80          # target fallback chunk size
CHUNK_OVERLAP = 0         # chunks never overlap: each line is indexed exactly once
MIN_CHUNK_CHARS = 40      # tiny leftovers (a closing brace, blank lines) are not indexed
MAX_FILE_CHUNKS = 60      # bound for very long docs/config files


@dataclass(frozen=True)
class Grammar:
    module: str
    function: str = "language"


@dataclass(frozen=True)
class Spec:
    id: str
    label: str
    extensions: tuple[str, ...]
    grammar: Grammar | None = None
    # node type -> how to name it
    functions: frozenset[str] = frozenset()
    containers: frozenset[str] = frozenset()   # classes/impls/modules that prefix method names
    variable_functions: frozenset[str] = frozenset()  # `const f = () => ...` style bindings
    calls: frozenset[str] = frozenset()
    raises: frozenset[str] = frozenset()
    catches: frozenset[str] = frozenset()
    guards: frozenset[str] = frozenset()
    returns: frozenset[str] = frozenset()
    imports: frozenset[str] = frozenset()
    comment_prefixes: tuple[str, ...] = ("//",)
    kind: str = "code"   # code | markup | config | data
    filenames: tuple[str, ...] = ()


def fs(*names: str) -> frozenset[str]:
    return frozenset(names)


C_LIKE_GUARDS = fs("if_statement", "while_statement", "switch_statement", "conditional_expression", "for_statement")
SPECS: tuple[Spec, ...] = (
    Spec("javascript", "JavaScript", (".js", ".mjs", ".cjs", ".jsx"), Grammar("tree_sitter_javascript"),
         functions=fs("function_declaration", "generator_function_declaration", "method_definition",
                      "function_expression", "arrow_function", "generator_function"),
         containers=fs("class_declaration", "class"), variable_functions=fs("variable_declarator", "pair", "assignment_expression"),
         calls=fs("call_expression", "new_expression"), raises=fs("throw_statement"), catches=fs("catch_clause"),
         guards=C_LIKE_GUARDS | fs("ternary_expression"), returns=fs("return_statement"), imports=fs("import_statement")),
    Spec("typescript", "TypeScript", (".ts", ".mts", ".cts"), Grammar("tree_sitter_typescript", "language_typescript"),
         functions=fs("function_declaration", "generator_function_declaration", "method_definition",
                      "function_expression", "arrow_function", "function_signature"),
         containers=fs("class_declaration", "abstract_class_declaration", "class", "interface_declaration", "internal_module"),
         variable_functions=fs("variable_declarator", "pair", "assignment_expression", "public_field_definition"),
         calls=fs("call_expression", "new_expression"), raises=fs("throw_statement"), catches=fs("catch_clause"),
         guards=C_LIKE_GUARDS | fs("ternary_expression"), returns=fs("return_statement"), imports=fs("import_statement")),
    Spec("tsx", "TypeScript (TSX)", (".tsx",), Grammar("tree_sitter_typescript", "language_tsx"),
         functions=fs("function_declaration", "method_definition", "function_expression", "arrow_function"),
         containers=fs("class_declaration", "abstract_class_declaration", "class"),
         variable_functions=fs("variable_declarator", "pair", "assignment_expression", "public_field_definition"),
         calls=fs("call_expression", "new_expression"), raises=fs("throw_statement"), catches=fs("catch_clause"),
         guards=C_LIKE_GUARDS | fs("ternary_expression"), returns=fs("return_statement"), imports=fs("import_statement")),
    Spec("go", "Go", (".go",), Grammar("tree_sitter_go"),
         functions=fs("function_declaration", "method_declaration", "func_literal"),
         variable_functions=fs("short_var_declaration", "var_spec"),
         calls=fs("call_expression"), raises=fs(), catches=fs(),
         guards=fs("if_statement", "for_statement", "expression_switch_statement", "type_switch_statement", "select_statement"),
         returns=fs("return_statement"), imports=fs("import_declaration")),
    Spec("java", "Java", (".java",), Grammar("tree_sitter_java"),
         functions=fs("method_declaration", "constructor_declaration", "lambda_expression", "compact_constructor_declaration"),
         containers=fs("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"),
         calls=fs("method_invocation", "object_creation_expression"), raises=fs("throw_statement"), catches=fs("catch_clause"),
         guards=C_LIKE_GUARDS | fs("enhanced_for_statement", "switch_expression", "ternary_expression"),
         returns=fs("return_statement"), imports=fs("import_declaration")),
    Spec("kotlin", "Kotlin", (".kt", ".kts"), Grammar("tree_sitter_kotlin"),
         functions=fs("function_declaration", "secondary_constructor", "anonymous_function"),
         containers=fs("class_declaration", "object_declaration", "companion_object"),
         calls=fs("call_expression"), raises=fs("throw_expression"), catches=fs("catch_block"),
         guards=fs("if_expression", "when_expression", "while_statement", "for_statement"),
         returns=fs("return_expression"), imports=fs("import_header", "import")),
    Spec("csharp", "C#", (".cs",), Grammar("tree_sitter_c_sharp"),
         functions=fs("method_declaration", "constructor_declaration", "local_function_statement", "operator_declaration",
                      "destructor_declaration"),
         containers=fs("class_declaration", "struct_declaration", "interface_declaration", "record_declaration",
                       "namespace_declaration", "file_scoped_namespace_declaration"),
         calls=fs("invocation_expression", "object_creation_expression"), raises=fs("throw_statement", "throw_expression"),
         catches=fs("catch_clause"), guards=C_LIKE_GUARDS | fs("foreach_statement", "switch_expression"),
         returns=fs("return_statement"), imports=fs("using_directive")),
    Spec("rust", "Rust", (".rs",), Grammar("tree_sitter_rust"),
         functions=fs("function_item", "function_signature_item", "closure_expression"),
         containers=fs("impl_item", "trait_item", "mod_item"), variable_functions=fs("let_declaration"),
         calls=fs("call_expression", "macro_invocation"), raises=fs(), catches=fs(),
         guards=fs("if_expression", "match_expression", "while_expression", "for_expression"),
         returns=fs("return_expression"), imports=fs("use_declaration")),
    Spec("ruby", "Ruby", (".rb", ".rake"), Grammar("tree_sitter_ruby"),
         functions=fs("method", "singleton_method", "lambda"),
         containers=fs("class", "module", "singleton_class"), variable_functions=fs("assignment"),
         calls=fs("call"), raises=fs(), catches=fs("rescue"),
         guards=fs("if", "unless", "if_modifier", "unless_modifier", "while", "case", "conditional"),
         returns=fs("return"), imports=fs(), comment_prefixes=("#",), filenames=("Rakefile", "Gemfile")),
    Spec("php", "PHP", (".php",), Grammar("tree_sitter_php", "language_php"),
         functions=fs("function_definition", "method_declaration", "anonymous_function", "arrow_function"),
         containers=fs("class_declaration", "interface_declaration", "trait_declaration", "enum_declaration"),
         variable_functions=fs("assignment_expression"),
         calls=fs("function_call_expression", "member_call_expression", "scoped_call_expression", "object_creation_expression"),
         raises=fs("throw_expression"), catches=fs("catch_clause"),
         guards=fs("if_statement", "while_statement", "switch_statement", "match_expression", "foreach_statement"),
         returns=fs("return_statement"), imports=fs("namespace_use_declaration"), comment_prefixes=("//", "#")),
    Spec("c", "C", (".c", ".h"), Grammar("tree_sitter_c"),
         functions=fs("function_definition"), calls=fs("call_expression"),
         guards=C_LIKE_GUARDS | fs("do_statement"), returns=fs("return_statement"), imports=fs("preproc_include")),
    Spec("cpp", "C++", (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"), Grammar("tree_sitter_cpp"),
         functions=fs("function_definition", "lambda_expression"),
         containers=fs("class_specifier", "struct_specifier", "namespace_definition"),
         variable_functions=fs("init_declarator"),
         calls=fs("call_expression", "new_expression"), raises=fs("throw_expression", "throw_statement"),
         catches=fs("catch_clause"), guards=C_LIKE_GUARDS | fs("for_range_loop", "do_statement"),
         returns=fs("return_statement"), imports=fs("preproc_include")),
    # Line-chunk fallback (no grammar bundled, or not code at all).
    Spec("swift", "Swift", (".swift",)), Spec("scala", "Scala", (".scala", ".sc")),
    Spec("dart", "Dart", (".dart",)), Spec("lua", "Lua", (".lua",), comment_prefixes=("--",)),
    Spec("r", "R", (".r", ".R"), comment_prefixes=("#",)), Spec("elixir", "Elixir", (".ex", ".exs"), comment_prefixes=("#",)),
    Spec("shell", "Shell", (".sh", ".bash", ".zsh"), comment_prefixes=("#",), kind="config"),
    Spec("sql", "SQL", (".sql",), comment_prefixes=("--",), kind="data"),
    Spec("markdown", "Markdown", (".md", ".mdx", ".markdown"), kind="markup", comment_prefixes=()),
    Spec("rst", "reStructuredText", (".rst",), kind="markup", comment_prefixes=()),
    Spec("text", "Text", (".txt",), kind="markup", comment_prefixes=(), filenames=("README", "CHANGELOG")),
    Spec("html", "HTML", (".html", ".htm", ".vue", ".svelte"), kind="markup", comment_prefixes=()),
    Spec("css", "CSS", (".css", ".scss", ".sass", ".less"), kind="markup", comment_prefixes=()),
    Spec("yaml", "YAML", (".yml", ".yaml"), kind="config", comment_prefixes=("#",)),
    Spec("toml", "TOML", (".toml",), kind="config", comment_prefixes=("#",)),
    Spec("json", "JSON", (".json",), kind="config", comment_prefixes=()),
    Spec("ini", "INI / env", (".ini", ".cfg", ".conf", ".properties"), kind="config", comment_prefixes=("#", ";")),
    Spec("terraform", "Terraform", (".tf", ".tfvars", ".hcl"), kind="config", comment_prefixes=("#", "//")),
    Spec("graphql", "GraphQL", (".graphql", ".gql"), kind="config", comment_prefixes=("#",)),
    Spec("proto", "Protocol Buffers", (".proto",), kind="config"),
    Spec("dockerfile", "Dockerfile", (".dockerfile",), kind="config", comment_prefixes=("#",), filenames=("Dockerfile",)),
    Spec("makefile", "Makefile", (".mk",), kind="config", comment_prefixes=("#",), filenames=("Makefile", "GNUmakefile")),
)
BY_ID = {spec.id: spec for spec in SPECS}
BY_EXTENSION = {extension.lower(): spec for spec in SPECS for extension in spec.extensions}
BY_FILENAME = {name: spec for spec in SPECS for name in spec.filenames}
# Lock/generated/minified files are noise and can be huge.
SKIP_FILES = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Cargo\.lock|composer\.lock|Gemfile\.lock"
    r"|go\.sum|.*\.min\.(js|css)|.*\.map|.*\.lock|.*\.(pb|generated|g)\.\w+"
    # License text is boilerplate, not knowledge about the code.
    r"|(LICEN[CS]E|COPYING|NOTICE)(\.(md|txt|rst))?)$", re.I,
)
# Never index (or send to an AI provider) files that conventionally hold credentials.
SECRET_FILES = re.compile(
    r"(^|/)(\.env[^/]*|[^/]*secrets?[^/]*|[^/]*credentials?[^/]*|[^/]*passwords?[^/]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*"
    r"|[^/]*\.(pem|key|p12|pfx|jks|keystore|crt|cer|asc|gpg|kdbx)|\.npmrc|\.pypirc|\.netrc|htpasswd|terraform\.tfstate[^/]*"
    r"|[^/]*\.tfvars|service[-_]account[^/]*\.json|google-services\.json|[^/]*serviceaccount[^/]*)$", re.I,
)
SECRET_CONTENT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}\b|\bgh[pousr]_[0-9A-Za-z]{36}\b"
    r"|\bxox[baprs]-[0-9A-Za-z-]{10,}|\bsk_(live|test)_[0-9A-Za-z]{20,}|\"private_key\"\s*:\s*\"-----BEGIN"
)
# Docs/config/data files are capped smaller than code: large JSON/YAML dumps are data, not knowledge.
MAX_NON_CODE_BYTES = 256_000
LANGUAGE_IDS = ("python", *(spec.id for spec in SPECS))
SUPPORTED_EXTENSIONS = sorted({".py", *BY_EXTENSION})

_parsers: dict[str, object] = {}
_parser_lock = threading.Lock()


def spec_for(path: str) -> Spec | None:
    pure = PurePosixPath(path)
    if SKIP_FILES.search(path) or SECRET_FILES.search(path):
        return None
    if pure.name in BY_FILENAME:
        return BY_FILENAME[pure.name]
    if pure.name.lower().startswith("dockerfile"):
        return BY_ID["dockerfile"]
    return BY_EXTENSION.get(pure.suffix.lower()) or BY_EXTENSION.get(pure.suffix)


def language_for(path: str) -> str | None:
    if SECRET_FILES.search(path):
        return None
    if PurePosixPath(path).suffix == ".py":
        return "python"
    spec = spec_for(path)
    return spec.id if spec else None


def is_supported(path: str) -> bool:
    return language_for(path) is not None


def skip_reason(path: str, text: str) -> str | None:
    """Why a supported file must still not be indexed (credentials or an oversized data file)."""
    if SECRET_CONTENT.search(text):
        return "contains what looks like a private key or API token"
    spec = spec_for(path)
    if spec is not None and spec.kind != "code" and len(text.encode("utf-8", "ignore")) > MAX_NON_CODE_BYTES:
        return f"{spec.label} file is larger than {MAX_NON_CODE_BYTES // 1000} KB"
    return None


def parser_for(spec: Spec):
    if spec.grammar is None:
        return None
    with _parser_lock:
        if spec.id not in _parsers:
            try:
                from tree_sitter import Language, Parser
                module = importlib.import_module(spec.grammar.module)
                _parsers[spec.id] = Parser(Language(getattr(module, spec.grammar.function)()))
            except (ImportError, AttributeError, ValueError, OSError):
                _parsers[spec.id] = None  # grammar unavailable: fall back to chunks
        return _parsers[spec.id]


def language_catalog() -> dict:
    """What the dashboard can index: extensions, special filenames and per-language mode."""
    return {
        "extensions": SUPPORTED_EXTENSIONS,
        "filenames": sorted(BY_FILENAME),
        "languages": [
            {"id": "python", "label": "Python", "mode": "functions", "extensions": [".py"]},
            *({"id": spec.id, "label": spec.label, "kind": spec.kind,
               "mode": "functions" if spec.grammar and parser_for(spec) is not None else "sections",
               "extensions": list(spec.extensions)} for spec in SPECS),
        ],
    }


def grammar_status() -> dict[str, bool]:
    return {spec.id: parser_for(spec) is not None for spec in SPECS if spec.grammar}


# ---------------------------------------------------------------------------- helpers

def text_of(node, source: bytes, limit: int = 200) -> str:
    value = " ".join(source[node.start_byte:node.end_byte].decode("utf-8", "replace").split())
    return value if len(value) <= limit else value[: limit - 3] + "..."


NAME_FIELDS = ("name", "declarator")
NAME_TYPES = {"identifier", "property_identifier", "field_identifier", "type_identifier", "name", "constant",
              "simple_identifier", "operator_name", "destructor_name", "qualified_identifier",
              "private_property_identifier", "namespace_identifier", "scoped_identifier"}


def declared_name(node, source: bytes) -> str | None:
    """Name of a function/method/class node across grammars."""
    target = node.child_by_field_name("name")
    if target is None:
        declarator = node.child_by_field_name("declarator")
        while declarator is not None and declarator.type not in NAME_TYPES:
            inner = declarator.child_by_field_name("declarator")
            if inner is None:
                inner = next((child for child in declarator.named_children if child.type in NAME_TYPES), None)
            declarator = inner
        target = declarator
    if target is None and node.type in {"impl_item"}:
        target = node.child_by_field_name("type")
    if target is None:
        target = next((child for child in node.named_children if child.type in NAME_TYPES), None)
    if target is None:
        return None
    name = text_of(target, source, 120)
    return name or None


def binding_name(node, source: bytes) -> str | None:
    """`const handler = () => {}`, `{ save: function() {} }`, `obj.f = function(){}`, Ruby `f = ->{}`."""
    parent = node.parent
    while parent is not None and parent.type in {"parenthesized_expression", "await_expression", "as_expression"}:
        parent = parent.parent
    if parent is None:
        return None
    for field_name in ("name", "key", "left", "pattern", "property"):
        target = parent.child_by_field_name(field_name)
        if target is not None and target.id != node.id:
            name = text_of(target, source, 120)
            if name and len(name) <= 120 and "\n" not in name:
                return name.replace("module.exports.", "").replace("exports.", "")
    if parent.type in {"short_var_declaration", "var_spec", "let_declaration", "init_declarator"}:
        first = parent.named_children[0] if parent.named_children else None
        if first is not None and first.id != node.id:
            return text_of(first, source, 120)
    # Route/event registration: app.get("/x", handler), router.post(...), on("event", fn), describe/it.
    if parent.type in {"arguments", "argument_list", "value_arguments"}:
        call = parent.parent
        if call is not None and call.type in {"call_expression", "call", "method_invocation"}:
            target = call_target(call, source)
            literal = next((child for child in parent.named_children
                            if child.type in {"string", "template_string", "interpreted_string_literal", "string_literal"}), None)
            verb = target.rsplit(".", 1)[-1]
            if literal is not None:
                label = text_of(literal, source, 80).strip("'\"`")
                if verb.lower() in HTTP_VERBS:
                    return f"{verb.upper()} {label}"
                return f"{verb}({label})"
            if verb in {"addEventListener", "on", "once", "subscribe", "use"}:
                return f"{verb} handler"
    return None


HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "all", "route"}


def call_target(node, source: bytes) -> str:
    for field_name in ("function", "method", "name", "constructor", "type"):
        target = node.child_by_field_name(field_name)
        if target is not None:
            if field_name in {"method", "name"} and node.child_by_field_name("object") is not None:
                return f"{text_of(node.child_by_field_name('object'), source, 60)}.{text_of(target, source, 60)}"
            if field_name == "method" and node.child_by_field_name("receiver") is not None:
                return f"{text_of(node.child_by_field_name('receiver'), source, 60)}.{text_of(target, source, 60)}"
            return text_of(target, source, 100)
    named = node.named_children
    return text_of(named[0], source, 100) if named else text_of(node, source, 100)


def preceding_doc(node, source: bytes, spec: Spec) -> str:
    """Comment block immediately above a declaration (JSDoc, ///, # ...)."""
    lines = []
    # `export function f` / `export default class`: the comment precedes the export wrapper.
    while node.parent is not None and node.parent.type in {"export_statement", "decorated_definition"} \
            and node.prev_named_sibling is None:
        node = node.parent
    if node.parent is not None and node.parent.type in {"variable_declarator", "lexical_declaration"}:
        node = node.parent
        if node.parent is not None and node.parent.type == "lexical_declaration":
            node = node.parent
    sibling = node.prev_named_sibling
    expected = node.start_point[0] - 1
    while sibling is not None and sibling.type in {"comment", "line_comment", "block_comment", "documentation_comment"}:
        if sibling.end_point[0] < expected - 0:
            break
        lines.insert(0, source[sibling.start_byte:sibling.end_byte].decode("utf-8", "replace"))
        expected = sibling.start_point[0] - 1
        sibling = sibling.prev_named_sibling
    text = "\n".join(lines)
    text = re.sub(r"\s*\*+/\s*$", "", text, flags=re.M)  # closing */ (also on one-line /** ... */)
    text = re.sub(r"^\s*(/\*\*?|\*/|\*|///?|#|--)\s?", "", text, flags=re.M)
    return " ".join(text.split())[:1400]


@dataclass
class Collected:
    calls: list[str] = field(default_factory=list)
    raises: list[str] = field(default_factory=list)
    catches: list[str] = field(default_factory=list)
    guards: list[str] = field(default_factory=list)
    returns: list[str] = field(default_factory=list)


GO_ERROR = re.compile(r"\b(?:errors\.New|fmt\.Errorf|errors\.Wrap\w*)\s*\(")
RUST_ERROR = re.compile(r"\b(?:panic!|unreachable!|Err)\s*\(")
RUBY_RAISE = {"raise", "fail"}


def collect_facts(node, source: bytes, spec: Spec) -> Collected:
    """Static facts inside one function body, not descending into nested functions."""
    facts = Collected()
    stack = list(reversed(node.named_children))
    while stack:
        current = stack.pop()
        kind = current.type
        if kind in spec.functions and current.id != node.id:
            continue  # nested functions are separate units
        if kind in spec.calls:
            name = call_target(current, source)
            facts.calls.append(name)
            if spec.id == "ruby" and name in RUBY_RAISE:
                arguments = current.child_by_field_name("arguments")
                facts.raises.append(text_of(arguments, source, 160) if arguments is not None else "raise")
            if spec.id == "rust" and kind == "macro_invocation" and name in {"panic", "panic!", "unreachable", "bail", "bail!"}:
                facts.raises.append(text_of(current, source, 160))
        elif kind in spec.raises:
            facts.raises.append(re.sub(r"^(throw|raise)\s+", "", text_of(current, source, 180)))
        elif kind in spec.catches:
            parameter = (current.child_by_field_name("parameter") or current.child_by_field_name("exceptions")
                         or next((child for child in current.named_children
                                  if "parameter" in child.type or child.type in {"exceptions", "catch_declaration"}), None))
            facts.catches.append(text_of(parameter, source, 120) if parameter is not None else "any error")
        elif kind in spec.guards:
            condition = current.child_by_field_name("condition") or current.child_by_field_name("value")
            facts.guards.append(text_of(condition if condition is not None else current, source, 120))
        elif kind in spec.returns:
            facts.returns.append(re.sub(r"^return\s*", "", text_of(current, source, 140)) or "None")
        stack.extend(reversed(current.named_children))
    body = source[node.start_byte:node.end_byte].decode("utf-8", "replace")
    if spec.id == "go":
        facts.raises.extend(match.group(0).rstrip("(") + "(...)" for match in GO_ERROR.finditer(body))
        if re.search(r"\bif\s+err\s*!=\s*nil", body):
            facts.catches.append("if err != nil")
    if spec.id == "rust":
        facts.raises.extend(match.group(0).rstrip("(") + "(...)" for match in RUST_ERROR.finditer(body))
        if "?" in re.sub(r"\"(?:[^\"\\]|\\.)*\"", "", body):
            facts.raises.append("propagates errors with ?")
    return facts


def unique(items: list[str], limit: int = 24) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))[:limit]


def file_imports(root, source: bytes, spec: Spec) -> list[str]:
    found = []
    stack = [root]
    while stack:
        current = stack.pop()
        if current.type in spec.imports:
            found.append(text_of(current, source, 300))
            continue
        if spec.id in {"javascript", "typescript", "tsx"} and current.type == "call_expression":
            target = call_target(current, source)
            if target == "require":
                found.append(text_of(current, source, 200))
        if spec.id == "ruby" and current.type == "call" and call_target(current, source) in {"require", "require_relative"}:
            found.append(text_of(current, source, 200))
        if current.type in spec.functions:
            continue
        stack.extend(current.named_children)
    return unique(found, 24)


def module_context(path: str, spec: Spec, imports: list[str], doc: str, type_fields: str = "") -> str:
    # "File imports" must stay last: xray_multi.import_map reads everything after it.
    return "\n".join([
        f"Parser: {LANGUAGES_VERSION}:{spec.id}",
        f"Language: {spec.label}",
        "File comment: " + doc[:1200],
        "Type fields: " + type_fields[:1500],
        "File imports:\n" + "\n".join(imports),
    ])[:6500]


def struct_fields(text: str, spec: Spec) -> str:
    """`RDB *redis.Client` / `private final RedisTemplate cache;` field -> package hints for receivers."""
    pairs = []
    if spec.id == "go":
        for name, package in re.findall(r"^\s+([A-Za-z_]\w*)\s+\*?\[?\]?\*?([a-z]\w*)\.[A-Z]\w*", text, re.M):
            pairs.append(f"{name}={package}")
    elif spec.id in {"java", "kotlin", "csharp", "typescript", "tsx"}:
        for type_name, name in re.findall(r"(?:private|protected|public|readonly|final|val|var)\s+(?:final\s+|readonly\s+)?([A-Z]\w*)(?:<[^>]*>)?\s+([a-z]\w*)\s*[;=]", text):
            pairs.append(f"{name}={type_name}")
    return ", ".join(dict.fromkeys(pairs))


def leading_file_comment(lines: list[str], spec: Spec) -> str:
    collected = []
    for line in lines[:40]:
        stripped = line.strip()
        if not stripped and not collected:
            continue
        if stripped.startswith(("/*", "*", "*/", "\"\"\"", "<?php")) or any(stripped.startswith(prefix) for prefix in spec.comment_prefixes if prefix):
            collected.append(re.sub(r"^(/\*\*?|\*/|\*|///?|#!?|--|<\?php)\s?", "", stripped))
            continue
        break
    return " ".join(" ".join(collected).split())[:1200]


def make_unit(path: str, qualname: str, occurrence: int, start: int, end: int, source_text: str,
              context: str, facts: FunctionFacts, language: str) -> CodeUnit:
    unit_key = sha256_text(json.dumps([path, qualname, occurrence]))
    return CodeUnit(
        unit_key=unit_key, file_path=path, qualname=qualname, language=language,
        start_line=start, end_line=end, source_code=source_text, source_sha256=sha256_text(source_text),
        context_text=context, context_sha256=sha256_text(context), facts=facts,
    )


# ---------------------------------------------------------------------------- extraction

class ParseLimit(ValueError):
    pass


def extract_functions(text: str, path: str, spec: Spec, max_chars: int) -> tuple[list[CodeUnit], set[int]] | None:
    """Units for every function in ``text``; None if the grammar is unavailable or fails badly."""
    parser = parser_for(spec)
    if parser is None:
        return None
    source = text.encode("utf-8")
    tree = parser.parse(source)
    root = tree.root_node
    lines = text.splitlines(keepends=True)
    imports = file_imports(root, source, spec)
    fields = struct_fields(text, spec)
    context = module_context(path, spec, imports, leading_file_comment(lines, spec), fields)
    units: list[CodeUnit] = []
    covered: set[int] = set()
    counts: dict[str, int] = {}

    def visit(node, scope: list[str]) -> None:
        kind = node.type
        if kind in spec.containers:
            name = declared_name(node, source)
            if kind == "impl_item":
                trait = node.child_by_field_name("trait")
                target = node.child_by_field_name("type")
                name = text_of(target, source, 80) if target is not None else name
                if trait is not None:
                    name = f"{name} as {text_of(trait, source, 60)}"
            inner = [*scope, name] if name else scope
            for child in node.named_children:
                visit(child, inner)
            return
        if kind in spec.functions:
            name = declared_name(node, source) if kind not in {"arrow_function", "function_expression", "func_literal",
                                                                 "lambda_expression", "closure_expression", "lambda",
                                                                 "anonymous_function", "generator_function"} else None
            if name is None:
                name = binding_name(node, source)
            # Unnamed callbacks (e.g. `items.map(x => x * 2)`) stay part of their parent.
            if name is None or (kind in {"arrow_function", "lambda_expression", "closure_expression", "lambda",
                                         "func_literal", "anonymous_function"} and node.end_point[0] - node.start_point[0] < 2):
                for child in node.named_children:
                    visit(child, scope)
                return
            if spec.id == "go" and kind == "method_declaration":
                receiver = node.child_by_field_name("receiver")
                receiver_type = re.findall(r"[A-Za-z_]\w*", text_of(receiver, source, 80)) if receiver is not None else []
                if receiver_type:
                    name = f"{receiver_type[-1]}.{name}"
            if spec.id == "ruby" and kind == "singleton_method":
                name = f"self.{name}"
            qualname = ".".join([*scope, name]).replace("::", ".")
            start, end = node.start_point[0] + 1, node.end_point[0] + 1
            # Include preceding decorators/annotations (Java/Kotlin/TS) that belong to it.
            sibling = node.prev_named_sibling
            while sibling is not None and sibling.type in {"decorator", "annotation", "marker_annotation", "attribute_item",
                                                           "attribute_list"} and sibling.end_point[0] >= start - 2:
                start = sibling.start_point[0] + 1
                sibling = sibling.prev_named_sibling
            source_text = "".join(lines[start - 1:end])
            if not source_text.strip():
                return
            if len(source_text) > max_chars:
                raise ParseLimit(f"{path}:{start} {qualname}: exceeds MAX_FUNCTION_CHARS.")
            facts = collect_facts(node, source, spec)
            # Signature: the declaration's own header (from the function node, not decorators/the class).
            body_node = node.child_by_field_name("body")
            header_end = body_node.start_byte if body_node is not None else node.end_byte
            own = source[node.start_byte:header_end].decode("utf-8", "replace")
            if binding_name(node, source) == name and node.parent is not None and node.parent.type in {
                    "variable_declarator", "pair", "assignment_expression", "field_definition", "public_field_definition"}:
                owner = node.parent
                own = source[owner.start_byte:header_end].decode("utf-8", "replace")
            signature = re.sub(r"\s*(=>|\{|=|:)?\s*$", "", " ".join(own.split()))[:300] or name
            occurrence = counts.get(qualname, 0)
            counts[qualname] = occurrence + 1
            units.append(make_unit(
                path, qualname, occurrence, start, end, source_text,
                context + (f"\nEnclosing scope: {'.'.join(scope)}" if scope else ""),
                FunctionFacts(
                    signature=signature, docstring=preceding_doc(node, source, spec),
                    calls=unique(facts.calls), imports=imports, returns=unique(facts.returns, 8),
                    raises=unique(facts.raises, 16), catches=unique(facts.catches, 12), guards=unique(facts.guards, 8),
                ),
                spec.id,
            ))
            covered.update(range(start, end + 1))
            for child in node.named_children:
                visit(child, [*scope, name, "<locals>"])
            return
        for child in node.named_children:
            visit(child, scope)

    visit(root, [])
    return units, covered


def chunk_units(text: str, path: str, spec: Spec, skip_lines: set[int] | None = None,
                max_chars: int = 60_000, imports: list[str] | None = None,
                type_fields: str = "") -> list[CodeUnit]:
    """Line-aligned chunks that break at headings, blank lines or top-level boundaries."""
    lines = text.splitlines(keepends=True)
    skip_lines = skip_lines or set()
    context = module_context(path, spec, imports or [], leading_file_comment(lines, spec), type_fields)
    segments: list[tuple[int, int]] = []
    start = None
    for number in range(1, len(lines) + 1):
        if number in skip_lines:
            if start is not None:
                segments.append((start, number - 1))
                start = None
            continue
        if start is None:
            start = number
        size = number - start + 1
        line = lines[number - 1]
        next_line = lines[number] if number < len(lines) else ""
        boundary = (
            (spec.id == "markdown" and re.match(r"#{1,4} \S", next_line))
            or (not line.strip() and size >= CHUNK_LINES // 2)
            or (next_line[:1].strip() and not line.strip() and size >= CHUNK_LINES // 3)
        )
        if size >= CHUNK_LINES or (boundary and (size >= 8 or spec.id == "markdown")):
            segments.append((start, number))
            start = None
    if start is not None:
        segments.append((start, len(lines)))
    units = []
    counts: dict[str, int] = {}
    for first, last in segments:
        while first <= last and not lines[first - 1].strip():
            first += 1
        while last >= first and not lines[last - 1].strip():
            last -= 1
        if first > last:
            continue
        body = "".join(lines[first - 1:last])
        if len(body.strip()) < MIN_CHUNK_CHARS:
            continue
        if len(body) > max_chars:
            body = body[:max_chars]
        heading = next((re.sub(r"^#+\s*", "", item.strip()) for item in lines[first - 1:last]
                        if spec.id == "markdown" and re.match(r"#{1,6} \S", item)), None)
        if heading:
            label = re.sub(r"[^\w .:/()-]+", "", heading)[:60].strip()
        elif skip_lines and spec.kind == "code":
            label = "module setup" if first == 1 else f"top-level code (lines {first}-{last})"
        else:
            label = f"lines {first}-{last}"
        qualname = f"{PurePosixPath(path).name} § {label}"
        occurrence = counts.get(qualname, 0)
        counts[qualname] = occurrence + 1
        units.append(make_unit(
            path, qualname, occurrence, first, last, body, context,
            FunctionFacts(signature=f"{spec.label} section, lines {first}-{last}", docstring=heading or ""),
            spec.id,
        ))
        if len(units) >= MAX_FILE_CHUNKS:
            break
    return units


def parse_source(text: str, path: str, max_chars: int = 60_000) -> list[CodeUnit]:
    """Index a non-Python file: functions via tree-sitter, everything else as chunks."""
    spec = spec_for(path)
    if spec is None:
        return []
    extracted = extract_functions(text, path, spec, max_chars) if spec.grammar else None
    if extracted is None:
        return chunk_units(text, path, spec, max_chars=max_chars)
    units, covered = extracted
    # Top-level statements outside every function (scripts, route tables, config objects).
    first_context = units[0].context_text if units else ""
    imports = first_context.split("File imports:\n", 1)[1].splitlines() if "File imports:\n" in first_context else []
    fields = re.search(r"Type fields: (.*)", first_context)
    leftovers = chunk_units(text, path, spec, skip_lines=covered, max_chars=max_chars, imports=imports,
                            type_fields=fields.group(1) if fields else "")
    # Skip leftovers that are only imports/package lines/comments.
    meaningful = [unit for unit in leftovers if not all(
        re.match(r"\s*($|import\b|package\b|use\b|using\b|#include|from\b|require|//|/\*|\*|#|}|\)|]|;|export \{|module\b"
                 r"|(const|let|var)\s+[\w{}, ]+\s*=\s*require\(|<\?php|namespace\b|'use strict'|\"use strict\")", line)
        for line in unit.source_code.splitlines()
    )]
    return [*units, *meaningful]
