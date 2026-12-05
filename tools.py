"""Core tools, the ToolSpec abstraction and deterministic argument validation.

Tool functions receive validated keyword arguments plus a `ToolContext` and return a string.
They signal model-fixable problems by raising `ToolError`; the dispatcher in agent.py turns
that into a tool result so the model can self-correct.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

JSON = dict[str, Any]


class ToolError(Exception):
    """A problem the model can fix (bad path, bad args, command failed, ...)."""


@dataclass
class ToolContext:
    """Per-session state shared with tools."""

    workdir: Path
    output_dir: Path  # where full outputs of truncated results are stored (outside workdir)
    bash_timeout: int = 120
    max_output_chars: int = 8000
    _output_counter: int = field(default=0, repr=False)

    def resolve(self, path: str) -> Path:
        p = Path(path).expanduser()
        return p if p.is_absolute() else (self.workdir / p)

    def clip(self, text: str) -> str:
        """Keep head+tail of oversized output; spill the full text to a file the model can read."""
        if len(text) <= self.max_output_chars:
            return text
        self._output_counter += 1
        self.output_dir.mkdir(parents=True, exist_ok=True)
        spill = self.output_dir / f"output_{self._output_counter:04d}.txt"
        spill.write_text(text, encoding="utf-8")
        half = self.max_output_chars // 2
        omitted = len(text) - 2 * half
        return (
            f"{text[:half]}\n\n[... {omitted} chars omitted by harness (output too large for the context). "
            "Do NOT try to read it all: narrow the command instead (grep -n PATTERN, head/tail -n 30, "
            f"sed -n 'A,Bp', wc -l). Full output is in {spill} for targeted grep ...]\n\n{text[-half:]}"
        )


ToolFn = Callable[..., str]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: JSON
    fn: ToolFn  # fn(ctx: ToolContext, **arguments) -> str

    def schema(self) -> JSON:
        """OpenAI `tools` entry."""
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


# --------------------------------------------------------------------------- arg validation

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def validate_args(schema: JSON, args: Any) -> list[str]:
    """Tiny JSON-schema subset validator (type, required, properties, enum, additionalProperties).

    Returns a list of human-readable problems; empty list means valid.
    """
    if not isinstance(args, dict):
        return [f"arguments must be a JSON object, got {type(args).__name__}"]
    problems: list[str] = []
    props: JSON = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            problems.append(f"missing required argument '{key}'")
    for key, value in args.items():
        if key not in props:
            if schema.get("additionalProperties", False) is False:
                problems.append(f"unexpected argument '{key}' (allowed: {', '.join(sorted(props))})")
            continue
        prop = props[key]
        expected = prop.get("type")
        if expected in _JSON_TYPES:
            ok = isinstance(value, _JSON_TYPES[expected])
            if expected in ("integer", "number") and isinstance(value, bool):
                ok = False
            if not ok:
                problems.append(f"argument '{key}' must be {expected}, got {type(value).__name__}")
                continue
        if "enum" in prop and value not in prop["enum"]:
            problems.append(f"argument '{key}' must be one of {prop['enum']}")
    return problems


# --------------------------------------------------------------------------- command execution

# Deterministic safety net: commands that are never legitimate for a coding task.
_BLOCKED_PATTERNS = [
    (
        re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?[a-zA-Z]*\s+(/|~|\$HOME)(\s|$|/\*)"),
        "recursive delete of / or ~",
    ),
    (re.compile(r"\bmkfs(\.\w+)?\b"), "filesystem formatting"),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:"), "fork bomb"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"), "power management"),
    (re.compile(r"\bdd\s+.*of=/dev/(sd|nvme|hd)"), "raw disk write"),
    (re.compile(r"\bgit\s+push\b.*(--force|-f\b)"), "force push"),
]

_CMD_ENV = {
    # Prevent interactive pagers/prompts from hanging the agent.
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
    "PIP_NO_INPUT": "1",
    "DEBIAN_FRONTEND": "noninteractive",
}


@dataclass
class CommandResult:
    exit_code: int | None  # None == timed out
    output: str


def run_command(command: str, cwd: Path, timeout: int) -> CommandResult:
    """Run a shell command in its own process group; kill the whole group on timeout."""
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        env={**os.environ, **_CMD_ENV},
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        return CommandResult(proc.returncode, out)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return CommandResult(None, out or "")


def _bash(ctx: ToolContext, command: str, timeout: int | None = None) -> str:
    for pattern, reason in _BLOCKED_PATTERNS:
        if pattern.search(command):
            raise ToolError(f"command blocked by harness policy ({reason}). Use a safer, scoped command.")
    limit = min(timeout or ctx.bash_timeout, 600)
    res = run_command(command, ctx.workdir, limit)
    if res.exit_code is None:
        return ctx.clip(
            f"Timed out after {limit}s (process group killed). Partial output:\n{res.output}\n"
            "Hint: long-running servers must be started in the background (`cmd > log 2>&1 &`), "
            "and interactive commands are not supported."
        )
    return ctx.clip(f"Exit code: {res.exit_code}\n{res.output}")


def _read_file(ctx: ToolContext, path: str, offset: int = 1, limit: int = 400) -> str:
    p = ctx.resolve(path)
    if not p.exists():
        raise ToolError(f"file not found: {p}")
    if p.is_dir():
        raise ToolError(f"{p} is a directory; use bash `ls` to list it")
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(offset, 1)
    if lines and start > len(lines):
        raise ToolError(f"offset {start} is past the end of the file ({len(lines)} lines)")
    # Page deterministically within the output budget instead of clipping: clipping a read would
    # spill to a new file, which the model then reads again => an endless loop.
    budget = ctx.max_output_chars - 200
    out: list[str] = []
    used = 0
    for i in range(start, min(start - 1 + max(limit, 1), len(lines)) + 1):
        row = f"{i:6d}\t{lines[i - 1][:1000]}"
        if out and used + len(row) + 1 > budget:
            break
        out.append(row)
        used += len(row) + 1
    end = start + len(out) - 1
    body = "\n".join(out) or "(empty file)"
    if end < len(lines):
        body += (
            f"\n[showing lines {start}-{end} of {len(lines)}; call read_file with offset={end + 1} for more]"
        )
    return body


def syntax_error(path: Path, text: str) -> str | None:
    """Deterministic syntax check for file types we can validate without dependencies."""
    if path.suffix == ".py":
        try:
            compile(text, str(path), "exec", dont_inherit=True)
        except SyntaxError as e:
            lineno = e.lineno or 1
            lines = text.splitlines()
            lo, hi = max(lineno - 3, 0), min(lineno + 2, len(lines))
            snippet = "\n".join(f"{i + 1:6d}\t{lines[i]}" for i in range(lo, hi))
            return f"SyntaxError: {e.msg} (line {lineno})\n{snippet}"
    elif path.suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as e:
            return f"JSON error: {e}"
    return None


def _write_file(ctx: ToolContext, path: str, content: str) -> str:
    p = ctx.resolve(path)
    if p.is_file() and p.read_text(encoding="utf-8", errors="replace") == content:
        raise ToolError(f"{p} already has exactly this content; nothing was written (no-op).")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    msg = f"Wrote {len(content.splitlines())} lines to {p}"
    error = syntax_error(p, content)
    if error:
        # Written anyway (resending a whole file is expensive); the model fixes it with edit_file.
        raise ToolError(f"{msg}, but the file is invalid. Fix it with edit_file:\n{error}")
    return msg


def _closest_region(text: str, needle: str) -> str:
    """Show the most similar region of the file, so the model can copy the exact text."""
    lines = text.splitlines()
    n = max(len(needle.splitlines()), 1)
    if not lines or len(lines) > 5000:
        return ""
    stripped = " ".join(needle.split())
    best, best_i = 0.0, 0
    for i in range(0, max(len(lines) - n + 1, 1)):
        window = "\n".join(lines[i : i + n])
        if " ".join(window.split()) == stripped:
            best, best_i = 1.0, i
            break
        ratio = difflib.SequenceMatcher(None, window, needle, autojunk=False).quick_ratio()
        if ratio > best:
            best, best_i = ratio, i
    if best < 0.5:
        return ""
    region = "\n".join(f"{j + 1:6d}\t{lines[j]}" for j in range(best_i, min(best_i + n, len(lines))))
    hint = "it matches except for whitespace/indentation" if best == 1.0 else f"{best:.0%} similar"
    return (
        f"\nClosest region (lines {best_i + 1}-{best_i + n}, {hint}); copy text exactly from here:\n{region}"
    )


def _edit_file(
    ctx: ToolContext, path: str, old_string: str, new_string: str, replace_all: bool = False
) -> str:
    p = ctx.resolve(path)
    if not p.exists():
        raise ToolError(f"file not found: {p}. Use write_file to create new files.")
    if not old_string:
        raise ToolError("old_string is empty. To create or overwrite a whole file use write_file.")
    if old_string == new_string:
        raise ToolError("old_string and new_string are identical; this edit would change nothing (no-op).")
    text = p.read_text(encoding="utf-8")
    count = text.count(old_string)
    if count == 0:
        raise ToolError(
            "old_string not found in file (it must match exactly, including whitespace)."
            + (_closest_region(text, old_string) or " Re-read the file with read_file.")
        )
    if count > 1 and not replace_all:
        raise ToolError(
            f"old_string occurs {count} times; include more surrounding context to make it unique, "
            "or set replace_all=true."
        )
    new_text = (
        text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    )
    error = syntax_error(p, new_text)
    if error and syntax_error(p, text) is None:
        # Atomic: never turn a valid file into an invalid one (typical: broken indentation).
        raise ToolError(f"edit rejected, the file was NOT changed: the result would be invalid.\n{error}")
    p.write_text(new_text, encoding="utf-8")
    msg = f"Edited {p}: replaced {count if replace_all else 1} occurrence(s)"
    if old_string in new_string:
        msg += " (note: new_string contains old_string, so repeating this edit would apply it again)"
    if error:
        msg += f"\nWarning: the file is still invalid (it already was before this edit):\n{error}"
    return msg


CORE_TOOLS: list[ToolSpec] = [
    ToolSpec(
        "bash",
        "Execute a shell command in the project directory and return exit code + combined stdout/stderr. "
        "Non-interactive; output is truncated if very long.",
        {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The bash command to execute."},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default 120, max 600)."},
            },
            "required": ["command"],
        },
        _bash,
    ),
    ToolSpec(
        "read_file",
        "Read a text file with line numbers. Use offset/limit for large files.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer", "description": "1-based first line (default 1)."},
                "limit": {"type": "integer", "description": "Max lines to return (default 400)."},
            },
            "required": ["path"],
        },
        _read_file,
    ),
    ToolSpec(
        "write_file",
        "Create or overwrite a file with the given content (parent directories are created). "
        ".py/.json files are syntax-checked after writing.",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        _write_file,
    ),
    ToolSpec(
        "edit_file",
        "Replace an exact, unique occurrence of old_string with new_string in a file. An edit that "
        "would make a valid .py/.json file invalid is rejected and the file is left unchanged.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old_string", "new_string"],
        },
        _edit_file,
    ),
]
