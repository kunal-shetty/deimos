"""
Codebase index: search code by symbol and structure, not raw text.

Python files are parsed with `ast` (classes, functions, methods, module
constants, with signatures and docstring first lines). JavaScript/TypeScript,
Go, Rust, Java/Kotlin, C# and Ruby use declaration patterns. The index lives
in .deimos/index.json and is refreshed per file by mtime and size, so only
changed files are re-parsed.

Tools:
  find_symbol      where is X defined (exact or fuzzy name, optional kind)
  list_symbols     outline of a file or directory
  find_references  where X is used (word-boundary matches minus definitions)
"""

from __future__ import annotations

import ast
import json
import os
import re
import threading
import warnings
from dataclasses import asdict, dataclass

from .base import BaseTool, is_dir_link

INDEX_FILE = os.path.join(".deimos", "index.json")
SKIP_DIRS = {".git", ".deimos", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target",
             ".mypy_cache", ".pytest_cache", ".next", ".tox", "coverage", "vendor"}
MAX_FILE_BYTES = 1_000_000
MAX_FILES = 20000

LANG_BY_EXT = {
    ".py": "python", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "java", ".cs": "csharp", ".rb": "ruby",
}

_PATTERNS = {
    "js": [
        (r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(([^)]*)\)", "function"),
        (r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)", "class"),
        (r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\(([^)]*)\)|[A-Za-z_$][\w$]*)\s*=>", "function"),
        (r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)", "interface"),
        (r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=", "type"),
        (r"^\s*(?:export\s+)?enum\s+([A-Za-z_$][\w$]*)", "enum"),
        (r"^\s{2,}(?:public\s+|private\s+|protected\s+|static\s+|async\s+|readonly\s+)*([A-Za-z_$][\w$]*)\s*\(([^)]*)\)\s*(?::\s*[^{]+)?\{", "method"),
    ],
    "go": [
        (r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(([^)]*)\)", "function"),
        (r"^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)", "class"),
    ],
    "rust": [
        (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)", "function"),
        (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)", "class"),
    ],
    "java": [
        (r"^\s*(?:public|private|protected|internal|abstract|final|data|open|sealed|\s)*(?:class|interface|enum|object)\s+([A-Za-z_]\w*)", "class"),
        (r"^\s*(?:public|private|protected|static|final|synchronized|override|suspend|\s)+[\w<>\[\],\s]*?\b([a-z_]\w*)\s*\(([^)]*)\)\s*(?:throws [^{]+)?\{", "method"),
        (r"^\s*fun\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", "function"),
    ],
    "csharp": [
        (r"^\s*(?:public|private|protected|internal|static|abstract|sealed|partial|\s)*(?:class|interface|struct|enum|record)\s+([A-Za-z_]\w*)", "class"),
        (r"^\s*(?:public|private|protected|internal|static|virtual|override|async|\s)+[\w<>\[\],?\s]+\s([A-Z]\w*)\s*\(([^)]*)\)", "method"),
    ],
    "ruby": [
        (r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[?!=]?)\s*(?:\(([^)]*)\))?", "method"),
        (r"^\s*(?:class|module)\s+([A-Z]\w*)", "class"),
    ],
}
_COMPILED = {lang: [(re.compile(p), kind) for p, kind in pats] for lang, pats in _PATTERNS.items()}
_JS_KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return", "constructor"}


@dataclass
class Symbol:
    name: str
    kind: str        # class | function | method | constant | interface | type | enum
    path: str        # relative to the project root, forward slashes
    line: int
    signature: str = ""
    parent: str = ""
    doc: str = ""

    @property
    def qualname(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name

    def describe(self) -> str:
        sig = f"  {self.signature}" if self.signature else ""
        doc = f"  -- {self.doc}" if self.doc else ""
        return f"{self.path}:{self.line}  {self.kind} {self.qualname}{sig}{doc}"


def parse_python(source: str, path: str) -> list[Symbol]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the project's own SyntaxWarnings would land in the UI
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    out: list[Symbol] = []

    def doc(node) -> str:
        d = ast.get_docstring(node) or ""
        return d.strip().splitlines()[0][:100] if d.strip() else ""

    def visit(nodes, parent=""):
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                out.append(Symbol(node.name, "class", path, node.lineno, f"({bases})" if bases else "", parent, doc(node)))
                visit(node.body, node.name if not parent else f"{parent}.{node.name}")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                try:
                    args = ast.unparse(node.args)
                except Exception:
                    args = ""
                ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
                prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
                out.append(Symbol(node.name, "method" if parent else "function", path, node.lineno,
                                  f"{prefix}({args}){ret}", parent, doc(node)))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and not parent:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and t.id.isupper():
                        out.append(Symbol(t.id, "constant", path, node.lineno))

    visit(tree.body)
    return out


def parse_by_pattern(source: str, path: str, lang: str) -> list[Symbol]:
    out = []
    for lineno, line in enumerate(source.splitlines(), 1):
        if len(line) > 400:
            continue
        for pattern, kind in _COMPILED.get(lang, []):
            m = pattern.match(line)
            if not m:
                continue
            name = m.group(1)
            if lang == "js" and name in _JS_KEYWORDS:
                continue
            sig = f"({m.group(2).strip()})" if m.lastindex and m.lastindex >= 2 and m.group(2) is not None else ""
            out.append(Symbol(name, kind, path, lineno, sig))
            break
    return out


class CodeIndex:
    def __init__(self, root: str | None = None):
        self.root = os.path.abspath(root or os.getcwd())
        self._files: dict[str, dict] = {}   # rel path -> {"mtime", "size", "symbols": [...]}
        self._lock = threading.Lock()
        self._loaded = False

    @property
    def path(self) -> str:
        return os.path.join(self.root, INDEX_FILE)

    def _load(self):
        if self._loaded:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("version") == 1:
                self._files = data.get("files", {})
        except (OSError, ValueError):
            self._files = {}
        self._loaded = True

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "files": self._files}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _walk(self, start: str):
        count = 0
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
                                 and not is_dir_link(os.path.join(dirpath, d)))
            for name in sorted(filenames):
                if os.path.splitext(name)[1].lower() in LANG_BY_EXT:
                    count += 1
                    if count > MAX_FILES:
                        return
                    yield os.path.join(dirpath, name)

    def refresh(self, start: str | None = None) -> int:
        """Re-parse files that changed since the last run. Returns how many were parsed."""
        with self._lock:
            self._load()
            start = os.path.abspath(start or self.root)
            if os.path.isfile(start):
                files = [start] if os.path.splitext(start)[1].lower() in LANG_BY_EXT else []
            else:
                files = list(self._walk(start))
            seen, parsed = set(), 0
            for full in files:
                rel = os.path.relpath(full, self.root).replace("\\", "/")
                seen.add(rel)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                cached = self._files.get(rel)
                if cached and cached["mtime"] == st.st_mtime and cached["size"] == st.st_size:
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    continue
                try:
                    with open(full, encoding="utf-8", errors="replace") as f:
                        source = f.read()
                except OSError:
                    continue
                lang = LANG_BY_EXT[os.path.splitext(full)[1].lower()]
                symbols = parse_python(source, rel) if lang == "python" else parse_by_pattern(source, rel, lang)
                self._files[rel] = {"mtime": st.st_mtime, "size": st.st_size,
                                    "symbols": [asdict(s) for s in symbols]}
                parsed += 1
            if os.path.isdir(start):  # forget deleted files under the scanned directory
                prefix = os.path.relpath(start, self.root).replace("\\", "/")
                prefix = "" if prefix == "." else prefix + "/"
                for rel in [r for r in self._files if r.startswith(prefix) and r not in seen]:
                    del self._files[rel]
            if parsed:
                self._save()
            return parsed

    def symbols(self) -> list[Symbol]:
        with self._lock:
            return [Symbol(**s) for entry in self._files.values() for s in entry["symbols"]]

    def find(self, name: str, kind: str | None = None, limit: int = 30) -> list[Symbol]:
        self.refresh()
        want = name.strip()
        leaf = want.rsplit(".", 1)[-1]
        exact, partial = [], []
        for s in self.symbols():
            if kind and s.kind != kind:
                continue
            if s.qualname == want or s.name == want or (s.name == leaf and s.qualname.endswith(want)):
                exact.append(s)
            elif leaf.lower() in s.name.lower():
                partial.append(s)
        exact.sort(key=lambda s: (s.path, s.line))
        partial.sort(key=lambda s: (len(s.name), s.path, s.line))
        return (exact or partial)[:limit]

    def outline(self, path: str) -> list[Symbol]:
        full = os.path.abspath(os.path.join(self.root, path))
        self.refresh(full)
        rel = os.path.relpath(full, self.root).replace("\\", "/")
        prefix = "" if rel == "." else rel
        out = [s for s in self.symbols() if s.path == prefix or s.path.startswith(prefix.rstrip("/") + "/") or not prefix]
        return sorted(out, key=lambda s: (s.path, s.line))

    def references(self, name: str, limit: int = 60) -> list[str]:
        self.refresh()
        leaf = name.rsplit(".", 1)[-1]
        pattern = re.compile(rf"(?<![\w$]){re.escape(leaf)}(?![\w$])")
        defs = {(s.path, s.line) for s in self.symbols() if s.name == leaf}
        hits = []
        for rel in sorted(self._files):
            try:
                with open(os.path.join(self.root, rel), encoding="utf-8", errors="replace") as f:
                    for lineno, line in enumerate(f, 1):
                        if pattern.search(line) and (rel, lineno) not in defs:
                            hits.append(f"{rel}:{lineno}: {line.strip()[:160]}")
                            if len(hits) >= limit:
                                return hits
            except OSError:
                continue
        return hits


_indexes: dict[str, CodeIndex] = {}


def get_index(root: str | None = None) -> CodeIndex:
    root = os.path.abspath(root or os.getcwd())
    if root not in _indexes:
        _indexes[root] = CodeIndex(root)
    return _indexes[root]


class FindSymbolTool(BaseTool):
    name = "find_symbol"
    kind = "read"
    description = (
        "Find where a class, function, method or constant is defined, by name (e.g. `Agent`, "
        "`Agent.run`, `parse_config`). Returns file:line, kind, signature and docstring summary. "
        "Faster and more precise than text search when you know the name; partial names match too."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Symbol name, optionally qualified (Class.method)."},
            "kind": {"type": "string", "enum": ["class", "function", "method", "constant", "interface", "type", "enum"]},
            "path": {"type": "string", "description": "Project root to search (default: working directory)."},
        },
        "required": ["name"],
    }

    def run(self, name: str, kind: str | None = None, path: str | None = None) -> str:
        found = get_index(path).find(name, kind)
        if not found:
            return f"No symbol matching {name!r}. Try search_codebase for a text search."
        return "\n".join(s.describe() for s in found)


class ListSymbolsTool(BaseTool):
    name = "list_symbols"
    kind = "read"
    description = (
        "Outline of the classes, functions and methods in a file or directory, with line numbers "
        "and signatures. Use it to understand a module's structure before reading it."
    )
    input_schema = {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "File or directory (default: the project)."}},
    }

    def run(self, path: str = ".") -> str:
        index = get_index()
        root = index.root
        if os.path.isabs(path):
            try:
                rel = os.path.relpath(path, root)
            except ValueError:  # another drive on Windows
                rel = ".."
            if rel.startswith(".."):  # e.g. a worktree: index that tree instead
                index, rel = get_index(path if os.path.isdir(path) else os.path.dirname(path)), (
                    "." if os.path.isdir(path) else os.path.basename(path))
            path = rel
        symbols = index.outline(path)
        if not symbols:
            return f"No symbols found in {path}."
        lines, last = [], None
        for s in symbols[:400]:
            if s.path != last:
                lines.append(f"{s.path}")
                last = s.path
            indent = "    " * (s.qualname.count(".") + 1)
            lines.append(f"{indent}{s.line:>5}  {s.kind} {s.name}{s.signature}")
        if len(symbols) > 400:
            lines.append(f"... {len(symbols) - 400} more; narrow the path.")
        return "\n".join(lines)


class FindReferencesTool(BaseTool):
    name = "find_references"
    kind = "read"
    description = (
        "Find where a symbol is used (calls, imports, mentions), excluding its definitions. Use "
        "before renaming or changing a function's signature to see what depends on it."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Symbol name (Class.method uses the last part)."},
            "path": {"type": "string", "description": "Project root to search (default: working directory)."},
        },
        "required": ["name"],
    }

    def run(self, name: str, path: str | None = None) -> str:
        hits = get_index(path).references(name)
        return "\n".join(hits) if hits else f"No references to {name!r} found."
