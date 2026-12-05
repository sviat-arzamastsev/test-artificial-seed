from __future__ import annotations

from pathlib import Path

import pytest

from tools import _BLOCKED_PATTERNS, CORE_TOOLS, ToolContext, ToolError, syntax_error, validate_args

TOOLS = {t.name: t for t in CORE_TOOLS}


def call(ctx: ToolContext, name: str, **kwargs: object) -> str:
    return TOOLS[name].fn(ctx, **kwargs)


# ------------------------------------------------------------------ validate_args

SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "limit": {"type": "integer"},
        "mode": {"type": "string", "enum": ["a", "b"]},
    },
    "required": ["path"],
}


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"path": "x"}, []),
        ({}, ["missing required argument 'path'"]),
        ({"path": 1}, ["argument 'path' must be string, got int"]),
        ({"path": "x", "limit": True}, ["argument 'limit' must be integer, got bool"]),
        ({"path": "x", "mode": "c"}, ["argument 'mode' must be one of ['a', 'b']"]),
        ("not a dict", ["arguments must be a JSON object, got str"]),
    ],
)
def test_validate_args(args: object, expected: list[str]) -> None:
    assert validate_args(SCHEMA, args) == expected


def test_validate_args_rejects_unknown_keys() -> None:
    problems = validate_args(SCHEMA, {"path": "x", "pth": "y"})
    assert len(problems) == 1 and "unexpected argument 'pth'" in problems[0]


# ------------------------------------------------------------------ bash


def test_bash_reports_exit_code(ctx: ToolContext) -> None:
    out = call(ctx, "bash", command="echo hi; exit 3")
    assert out.startswith("Exit code: 3") and "hi" in out


def test_bash_timeout_kills_and_hints(ctx: ToolContext) -> None:
    out = call(ctx, "bash", command="sleep 5", timeout=1)
    assert "Timed out after 1s" in out


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("rm -rf /", True),
        ("rm -rf ~", True),
        ("git push --force origin main", True),
        ("rm -rf build/", False),
        ("ls", False),
    ],
)
def test_dangerous_command_policy(command: str, blocked: bool) -> None:
    # Only the regex policy is tested; nothing is executed.
    assert any(p.search(command) for p, _ in _BLOCKED_PATTERNS) is blocked


def test_clip_keeps_head_and_tail_and_spills(ctx: ToolContext) -> None:
    text = "HEAD" + "x" * 10_000 + "TAIL"
    clipped = ctx.clip(text)
    assert clipped.startswith("HEAD") and clipped.endswith("TAIL") and len(clipped) < 5000
    spill = next(ctx.output_dir.glob("output_*.txt"))
    assert spill.read_text() == text


# ------------------------------------------------------------------ read_file


def test_read_file_pages_within_budget_without_spilling(ctx: ToolContext, workdir: Path) -> None:
    (workdir / "big.txt").write_text("\n".join(f"line {i} " + "y" * 80 for i in range(1, 501)))
    out = call(ctx, "read_file", path="big.txt")
    assert len(out) <= ctx.max_output_chars
    assert "call read_file with offset=" in out
    assert not ctx.output_dir.exists()  # paging, not clipping+spilling


def test_read_file_offset_past_end(ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match="past the end"):
        call(ctx, "read_file", path="app.py", offset=100)


def test_read_file_missing(ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match="file not found"):
        call(ctx, "read_file", path="nope.py")


# ------------------------------------------------------------------ write_file


def test_write_file_creates_dirs(ctx: ToolContext, workdir: Path) -> None:
    assert "Wrote 1 lines" in call(ctx, "write_file", path="pkg/mod.py", content="x = 1\n")
    assert (workdir / "pkg/mod.py").read_text() == "x = 1\n"


def test_write_file_identical_content_is_a_noop_error(ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match="no-op"):
        call(ctx, "write_file", path="app.py", content="def add(a, b):\n    return a + b\n")


def test_write_file_reports_syntax_error_but_writes(ctx: ToolContext, workdir: Path) -> None:
    with pytest.raises(ToolError, match="SyntaxError"):
        call(ctx, "write_file", path="bad.py", content="def f(:\n")
    assert (workdir / "bad.py").exists()


# ------------------------------------------------------------------ edit_file


def test_edit_file_replaces_unique(ctx: ToolContext, workdir: Path) -> None:
    call(ctx, "edit_file", path="app.py", old_string="a + b", new_string="b + a")
    assert "b + a" in (workdir / "app.py").read_text()


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [("", "x", "empty"), ("a + b", "a + b", "no-op"), ("a - b", "x", "not found")],
)
def test_edit_file_rejects_useless_edits(ctx: ToolContext, old: str, new: str, match: str) -> None:
    with pytest.raises(ToolError, match=match):
        call(ctx, "edit_file", path="app.py", old_string=old, new_string=new)


def test_edit_file_not_found_shows_closest_region(ctx: ToolContext) -> None:
    with pytest.raises(ToolError) as e:
        call(ctx, "edit_file", path="app.py", old_string="return  a +  b", new_string="x")
    assert "whitespace/indentation" in str(e.value) and "return a + b" in str(e.value)


def test_edit_file_ambiguous_needs_replace_all(ctx: ToolContext, workdir: Path) -> None:
    (workdir / "dup.py").write_text("x = 1\nx = 1\n")
    with pytest.raises(ToolError, match="occurs 2 times"):
        call(ctx, "edit_file", path="dup.py", old_string="x = 1", new_string="x = 2")
    call(ctx, "edit_file", path="dup.py", old_string="x = 1", new_string="x = 2", replace_all=True)
    assert (workdir / "dup.py").read_text() == "x = 2\nx = 2\n"


def test_edit_that_breaks_syntax_is_rejected_atomically(ctx: ToolContext, workdir: Path) -> None:
    before = (workdir / "app.py").read_text()
    with pytest.raises(ToolError, match="edit rejected"):
        call(ctx, "edit_file", path="app.py", old_string="    return", new_string="        return\n  oops")
    assert (workdir / "app.py").read_text() == before


def test_edit_warns_when_new_contains_old(ctx: ToolContext) -> None:
    out = call(ctx, "edit_file", path="app.py", old_string="a + b", new_string="(a + b)")
    assert "repeating this edit would apply it again" in out


def test_syntax_error_helper() -> None:
    assert syntax_error(Path("x.py"), "ok = 1\n") is None
    assert "SyntaxError" in (syntax_error(Path("x.py"), "if True\n") or "")
    assert "JSON error" in (syntax_error(Path("x.json"), "{bad") or "")
    assert syntax_error(Path("x.txt"), "{bad") is None
