"""code_navigation skill tools: compact repository overview and symbol search."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tools import ToolContext, ToolError, ToolSpec

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
}
_TEXT_SUFFIXES = {
    ".py",
    ".sql",
    ".md",
    ".toml",
    ".txt",
    ".cfg",
    ".ini",
    ".json",
    ".yaml",
    ".yml",
    ".sh",
    ".js",
    ".ts",
}


def _files(root: Path) -> list[Path]:
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and not any(part in _SKIP_DIRS for part in p.relative_to(root).parts)
    )


def _py_outline(path: Path) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError as e:
        return f"  !! SyntaxError line {e.lineno}: {e.msg}"
    items = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            items.append(f"def {node.name}():{node.lineno}")
        elif isinstance(node, ast.ClassDef):
            methods = [n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            items.append(f"class {node.name}:{node.lineno}" + (f" [{', '.join(methods)}]" if methods else ""))
    return "  " + "; ".join(items) if items else ""


def _repo_map(ctx: ToolContext, path: str = ".") -> str:
    root = ctx.resolve(path)
    if not root.is_dir():
        raise ToolError(f"not a directory: {root}")
    out = []
    for f in _files(root)[:300]:
        rel = f.relative_to(root)
        size = f.stat().st_size
        lines = (
            f.read_text(encoding="utf-8", errors="replace").count("\n") if f.suffix in _TEXT_SUFFIXES else 0
        )
        out.append(f"{rel}  ({lines} lines)" if lines else f"{rel}  ({size} bytes)")
        if f.suffix == ".py":
            outline = _py_outline(f)
            if outline:
                out.append(outline)
    return ctx.clip("\n".join(out) or "(empty directory)")


def _find_symbol(ctx: ToolContext, name: str, path: str = ".", max_matches: int = 40) -> str:
    if not re.fullmatch(r"[A-Za-z_][\w.]*", name):
        raise ToolError("name must be an identifier (letters, digits, _ and .)")
    root = ctx.resolve(path)
    rx = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    definition = re.compile(rf"^\s*(async\s+def|def|class)\s+{re.escape(name.split('.')[-1])}\b")
    defs: list[str] = []
    uses: list[str] = []
    for f in _files(root):
        if f.suffix not in _TEXT_SUFFIXES:
            continue
        for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if rx.search(line):
                entry = f"{f.relative_to(root)}:{i}: {line.strip()[:160]}"
                (defs if definition.match(line) else uses).append(entry)
    out = [f"definitions ({len(defs)}):", *defs[:10], f"usages ({len(uses)}):", *uses[:max_matches]]
    if len(uses) > max_matches:
        out.append(f"... {len(uses) - max_matches} more")
    return ctx.clip("\n".join(out))


TOOLS = [
    ToolSpec(
        "repo_map",
        "Compact map of a directory: files with line counts and top-level Python classes/functions.",
        {"type": "object", "properties": {"path": {"type": "string"}}},
        _repo_map,
    ),
    ToolSpec(
        "find_symbol",
        "Find definitions and usages of an identifier (word-boundary match) with file:line.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "path": {"type": "string"},
                "max_matches": {"type": "integer"},
            },
            "required": ["name"],
        },
        _find_symbol,
    ),
]
