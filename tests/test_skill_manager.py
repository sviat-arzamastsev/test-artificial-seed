from __future__ import annotations

from pathlib import Path

import pytest

from skill_manager import SkillManager, _split_frontmatter
from tools import ToolContext, ToolError

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def sm() -> SkillManager:
    return SkillManager(ROOT / "skills")


def test_frontmatter_parsing() -> None:
    meta, body = _split_frontmatter("---\nname: x\ndescription: 'd: e'\n---\nBody")
    assert meta == {"name": "x", "description": "d: e"} and body == "Body"
    assert _split_frontmatter("no header") == ({}, "no header")


def test_all_skills_have_description_and_triggers(sm: SkillManager) -> None:
    assert len(sm.skills) >= 6
    for skill in sm.skills.values():
        assert skill.description and skill.triggers, skill.name
        assert len(skill.body.splitlines()) < 150, skill.name


def test_index_is_deterministic_and_compact(sm: SkillManager) -> None:
    index = sm.index_text()
    assert index == SkillManager(ROOT / "skills").index_text()
    names = [line.split(":")[0][2:] for line in index.splitlines()]
    assert names == sorted(names)
    assert "## " not in index  # no skill bodies in the system prompt


def test_suggest_matches_whole_words(sm: SkillManager) -> None:
    assert "git_workflow" in sm.suggest("Please commit the changes to git")
    assert "pytest_testing" in sm.suggest("write unit tests")
    assert "git_workflow" not in sm.suggest("digit gitter")  # no substring matches


def test_load_returns_instructions_and_tool_schemas(sm: SkillManager) -> None:
    text = sm.load("log_debugging")
    assert text.startswith("# Skill loaded: log_debugging")
    assert "log_errors" in text and "parameters:" in text


def test_reload_is_short_while_in_context_and_full_after_elision(sm: SkillManager) -> None:
    full = sm.load("log_debugging")
    assert "already loaded" in sm.load("log_debugging")  # no duplicate text in the context
    # Compaction elided the body: sync_in_context sees no skill text any more -> full text again.
    sm.sync_in_context(
        [{"role": "tool", "content": "[elided by context compaction: instructions of skill ...]"}]
    )
    assert sm.load("log_debugging") == full
    sm.sync_in_context([{"role": "tool", "content": full}])
    assert sm.in_context == {"log_debugging"}


def test_suggest_is_ranked_and_capped(sm: SkillManager) -> None:
    task = "Add SQL migrations to the sqlite database schema, fix the table, and commit to git"
    assert sm.suggest(task) == ["sqlite_migrations", "git_workflow"]
    assert len(sm.suggest(Path(ROOT / "bench/task.md").read_text())) == 2
    assert sm.suggest("nothing relevant here") == []


def test_suggest_counts_plural_forms_once(sm: SkillManager) -> None:
    assert sm.suggest("tests test tests", limit=5) == ["pytest_testing"]
    assert "log_debugging" in sm.suggest("look at the stack traces", limit=5)


def test_just_in_time_hint_once_per_skill(sm: SkillManager) -> None:
    hint = sm.hint_for_call("bash", {"command": "tail -n 50 server.log"}, "Exit code: 0")
    assert hint is not None and "'log_debugging'" in hint
    assert sm.hint_for_call("bash", {"command": "grep ERROR server.log"}, "") is None  # only once
    hint = sm.hint_for_call(
        "write_file", {"path": "migrations/001_init.sql", "content": "CREATE TABLE t();"}, ""
    )
    assert hint is not None and "'sqlite_migrations'" in hint
    sm.load("pytest_testing")
    assert sm.hint_for_call("bash", {"command": "python -m pytest -q"}, "") is None  # already loaded


def test_hint_from_file_content(sm: SkillManager) -> None:
    hint = sm.hint_for_call("read_file", {"path": "app/main.py"}, "1\tfrom fastapi import FastAPI")
    assert hint is not None and "'fastapi_dev'" in hint


def test_unknown_skill(sm: SkillManager) -> None:
    with pytest.raises(ToolError, match="unknown skill"):
        sm.load("nope")


def test_skill_tool_auto_loads_owner(sm: SkillManager, ctx: ToolContext) -> None:
    out = sm.call_tool(ctx, "repo_map", {})
    assert "auto-loaded skill 'code_navigation'" in out and "app.py" in out
    assert "code_navigation" in sm.loaded


def test_skill_tool_accepts_json_string_arguments(sm: SkillManager, ctx: ToolContext) -> None:
    assert "definitions (1)" in sm.call_tool(ctx, "find_symbol", '{"name": "add"}')


def test_skill_tool_validates_arguments(sm: SkillManager, ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match="missing required argument 'name'"):
        sm.call_tool(ctx, "find_symbol", {})
    with pytest.raises(ToolError, match="unknown skill tool"):
        sm.call_tool(ctx, "does_not_exist", {})


def test_pinned_context_is_compact(sm: SkillManager) -> None:
    assert sm.pinned_context() == ""
    full = sm.load("sqlite_migrations")
    pinned = sm.pinned_context()
    assert "sqlite_query" in pinned and len(pinned) < len(full) / 2


def test_log_errors_groups_traces_and_http_errors(sm: SkillManager, ctx: ToolContext, workdir: Path) -> None:
    log = [
        '2026-01-01 10:00:00 INFO "GET /items/5 HTTP/1.1" 500',
        "2026-01-01 10:00:00 ERROR Exception in ASGI application",
        "Traceback (most recent call last):",
        '  File "/usr/lib/python3/site-packages/lib.py", line 1, in x',
        "    lib()",
        '  File "/srv/app/main.py", line 9, in get_item',
        "    return row[0]",
        "TypeError: 'NoneType' object is not subscriptable",
        '2026-01-01 10:00:01 INFO "GET /items/7 HTTP/1.1" 500',
        "Traceback (most recent call last):",
        '  File "/srv/app/main.py", line 9, in get_item',
        "    return row[0]",
        "TypeError: 'NoneType' object is not subscriptable",
        "2026-01-01 10:00:02 ERROR payment failed for order 123",
        "2026-01-01 10:00:03 ERROR payment failed for order 456",
        'Exception in thread "main" java.lang.NullPointerException: boom',
        "\tat com.acme.App.run(App.java:10)",
    ]
    (workdir / "app.log").write_text("\n".join(log))
    sm.load("log_debugging")
    out = sm.call_tool(ctx, "log_errors", {"path": "app.log"})
    assert "Stack traces: 3 in 2 groups" in out
    assert "x2 at lines 3, 10" in out
    assert "site-packages" not in out and "lib()" not in out  # library frames omitted
    assert "x2 (first at line 14)" in out  # normalized message grouping
    assert "500 GET /items/{n}: x2" in out
