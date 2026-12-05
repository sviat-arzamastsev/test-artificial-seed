"""code_quality skill tools."""

from __future__ import annotations

import shlex
import shutil

from tools import ToolContext, ToolSpec, run_command


def _lint(ctx: ToolContext, path: str = ".", fix: bool = False) -> str:
    target = shlex.quote(path)
    commands = []
    if shutil.which("ruff"):
        commands.append(f"ruff check {'--fix ' if fix else ''}--output-format=concise {target}")
        commands.append(f"ruff format {'' if fix else '--check '}{target}")
    if shutil.which("mypy"):
        commands.append(f"mypy --ignore-missing-imports --no-error-summary {target}")
    if not commands:
        return "Neither ruff nor mypy is installed; skipping static checks."
    parts = []
    for cmd in commands:
        res = run_command(cmd, ctx.workdir, timeout=180)
        status = "timeout" if res.exit_code is None else f"exit {res.exit_code}"
        parts.append(f"$ {cmd}  [{status}]\n{res.output.strip() or '(no output)'}")
    return ctx.clip("\n\n".join(parts))


TOOLS = [
    ToolSpec(
        "lint",
        "Run ruff (lint + format check) and mypy on a path; fix=true applies safe auto-fixes.",
        {"type": "object", "properties": {"path": {"type": "string"}, "fix": {"type": "boolean"}}},
        _lint,
    )
]
