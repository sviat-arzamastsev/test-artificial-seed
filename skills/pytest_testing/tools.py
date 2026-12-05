"""pytest_testing skill tools."""

from __future__ import annotations

import shlex
import sys

from tools import ToolContext, ToolSpec, run_command


def _run_pytest(ctx: ToolContext, target: str = "", keyword: str = "", first_failure: bool = False) -> str:
    cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", "--no-header"]
    if first_failure:
        cmd.append("-x")
    if keyword:
        cmd += ["-k", keyword]
    if target:
        cmd += shlex.split(target)
    res = run_command(shlex.join(cmd), ctx.workdir, timeout=300)
    if res.exit_code is None:
        return ctx.clip("pytest timed out after 300s (a test may hang). Partial output:\n" + res.output)
    meaning = {
        0: "all passed",
        1: "some tests failed",
        2: "interrupted",
        4: "usage error",
        5: "no tests collected",
    }
    header = f"pytest exit code {res.exit_code} ({meaning.get(res.exit_code, 'error')})"
    return ctx.clip(f"{header}\n{res.output.strip()}")


TOOLS = [
    ToolSpec(
        "run_pytest",
        "Run pytest with compact output (-q --tb=short). Returns exit code meaning and failures.",
        {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Test path / node id(s), default: all."},
                "keyword": {"type": "string", "description": "-k expression."},
                "first_failure": {"type": "boolean", "description": "Stop at first failure (-x)."},
            },
        },
        _run_pytest,
    )
]
