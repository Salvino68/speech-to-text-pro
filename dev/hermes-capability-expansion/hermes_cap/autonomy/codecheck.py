"""
Static security check for model-generated Python (capability and test code).

The code is parsed with ``ast`` only — it is NEVER imported or executed in the
calling process. This check is defence in depth; the hard boundary is the
bwrap sandbox (no network, no host data, resource limits).

Rules:
  * imports only from a small allowlist of side-effect-free stdlib modules,
  * no dynamic execution / introspection builtins, no file access,
  * no dunder attribute access (blocks the usual sandbox-escape chains),
  * capability code must define ``run(input_text, params)`` at module level.
"""

import ast
import re
from dataclasses import dataclass, field

ALLOWED_IMPORTS = frozenset({
    "json", "csv", "math", "statistics", "re", "datetime", "collections",
    "itertools", "functools", "io", "string", "textwrap", "decimal",
    "fractions", "random", "typing", "dataclasses", "heapq", "bisect",
    "operator", "enum", "hashlib", "base64", "binascii", "difflib",
    "unicodedata", "calendar", "copy", "numbers", "html",
    "urllib.parse", "struct", "array", "cmath", "abc",
    "__future__",
})

# Attribute names that must never be touched on any object: stdlib modules
# re-export os/sys (random._os, calendar.sys, io.open ...), which would give
# generated code a way around the import allowlist.
FORBIDDEN_ATTRS = frozenset({
    "os", "sys", "subprocess", "socket", "importlib", "builtins", "pathlib", "shutil",
    "ctypes", "signal", "threading", "multiprocessing", "posix", "posixpath", "nt",
    "warnings", "linecache", "tokenize", "codecs", "tempfile", "glob", "fnmatch",
    "pickle", "marshal", "shelve", "runpy", "pkgutil", "inspect", "gc", "atexit",
    "open", "open_code", "FileIO", "popen", "system", "spawn", "fork", "kill",
    "environ", "modules", "path_hooks", "meta_path", "exit", "remove", "unlink",
    "rmdir", "mkdir", "makedirs", "listdir", "scandir", "walk", "chdir", "getenv",
    "putenv", "execv", "execve", "startfile", "load_module", "import_module",
    "request", "urlopen", "urlretrieve", "gettrace", "settrace", "setprofile",
})

FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "compile", "__import__", "open", "input", "breakpoint",
    "globals", "locals", "vars", "getattr", "setattr", "delattr",
    "memoryview", "exit", "quit", "help",
})


@dataclass
class CodeCheckResult:
    ok: bool
    violations: list = field(default_factory=list)
    imports: list = field(default_factory=list)
    lines: int = 0
    functions: list = field(default_factory=list)


def check_code(source: str, *, require_run: bool = True, extra_imports=()) -> CodeCheckResult:
    res = CodeCheckResult(ok=False, lines=len(source.splitlines()))
    if len(source) > 200_000:
        res.violations.append("Quelltext zu gross")
        return res
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        res.violations.append(f"Syntaxfehler Zeile {exc.lineno}: {exc.msg}")
        return res

    allowed = ALLOWED_IMPORTS | frozenset(extra_imports)

    def _import_ok(name: str) -> bool:
        return name in allowed or name.split(".")[0] in allowed

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                res.imports.append(alias.name)
                if not _import_ok(alias.name):
                    res.violations.append(f"Zeile {node.lineno}: Import '{alias.name}' nicht erlaubt")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            res.imports.append(mod)
            if node.level or not _import_ok(mod):
                res.violations.append(f"Zeile {node.lineno}: Import aus '{mod or '.'}' nicht erlaubt")
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_") or alias.name in FORBIDDEN_ATTRS:
                    res.violations.append(
                        f"Zeile {node.lineno}: Import von '{alias.name}' aus '{mod}' nicht erlaubt")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                res.violations.append(f"Zeile {node.lineno}: '{node.id}' ist nicht erlaubt")
            elif node.id.startswith("__") and node.id.endswith("__") and node.id != "__name__":
                res.violations.append(f"Zeile {node.lineno}: Dunder-Name '{node.id}' nicht erlaubt")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                res.violations.append(
                    f"Zeile {node.lineno}: privates Attribut '.{node.attr}' nicht erlaubt")
            elif node.attr in FORBIDDEN_ATTRS:
                res.violations.append(
                    f"Zeile {node.lineno}: Attribut '.{node.attr}' nicht erlaubt")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            pass
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # getattr-free dunder smuggling via str.format / f-string attribute access
            if re.search(r"[.\[]\s*_", node.value) and "{" in node.value or any(
                k in node.value for k in ("__class__", "__globals__", "__builtins__",
                                          "__subclasses__", "__import__", "__mro__")
            ):
                res.violations.append(
                    f"Zeile {node.lineno}: verdaechtige Dunder-Zeichenkette")

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            res.functions.append(node.name)

    if require_run:
        run = next((n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "run"), None)
        if run is None:
            res.violations.append("Funktion run(input_text, params) fehlt auf Modulebene")
        else:
            n_args = len(run.args.posonlyargs) + len(run.args.args)
            if n_args != 2 or run.args.vararg or run.args.kwarg:
                res.violations.append("run() muss genau zwei Parameter haben: input_text, params")

    res.violations = sorted(set(res.violations))
    res.ok = not res.violations
    return res
