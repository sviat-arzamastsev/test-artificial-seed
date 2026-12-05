from __future__ import annotations

import json
import re
from pathlib import Path

import benchmark
from benchmark import RunResult, apply_usage, generate_server_log, render_markdown


def test_server_log_is_deterministic_and_well_formed() -> None:
    app_dir = benchmark.FIXTURE / "app"
    log = generate_server_log(app_dir)
    assert log == generate_server_log(app_dir)
    lines = log.splitlines()
    assert len(lines) == 500
    # Every traceback is complete (has an exception line), none is cut by the 500-line limit.
    starts = [i for i, line in enumerate(lines) if line.startswith("Traceback")]
    assert len(starts) >= 10
    for i in starts:
        tail = lines[i : i + 20]
        assert any(re.match(r"^\w[\w.]*(Error|Exception):", t) for t in tail)


def test_large_noisy_log_keeps_base_errors_and_adds_external_noise() -> None:
    app_dir = benchmark.FIXTURE / "app"
    log = generate_server_log(app_dir, n_lines=3000, extra_noise=True)
    lines = log.splitlines()
    assert len(lines) == 3000
    assert log.count("ConnectionRefusedError") >= 5  # external, library-only distractor
    assert (
        log.count("no such column: writer") >= 20
        and log.count("'NoneType' object is not subscriptable") >= 20
    )
    # The 500-line log of runs 1-2 is reproducible: extra noise uses an independent RNG.
    assert generate_server_log(app_dir) == generate_server_log(app_dir, n_lines=500, extra_noise=False)


def test_traceback_line_numbers_point_at_fixture_code() -> None:
    app_dir = benchmark.FIXTURE / "app"
    log = generate_server_log(app_dir)
    m = re.search(r'File "/srv/bookshelf/app/main.py", line (\d+), in get_book\n\s+(.+)', log)
    assert m is not None
    assert (app_dir / "main.py").read_text().splitlines()[int(m.group(1)) - 1].strip() == m.group(2).strip()


def test_apply_usage_parses_both_harness_formats(tmp_path: Path) -> None:
    log = tmp_path / "u.jsonl"
    records = [
        {"event": "llm_call", "prompt_tokens": 100, "completion_tokens": 5, "cached_tokens": 50},
        {"event": "summary_call", "prompt_tokens": 120, "completion_tokens": 40, "cached_tokens": 100},
        {"event": "compaction", "kind": "summarize"},
        {"event": "tool", "name": "load_skill", "ok": True, "detail": "log_debugging"},
        {"event": "tool", "name": "skill_tool", "ok": True, "detail": "log_errors"},
        {"event": "tool", "name": "edit_file", "ok": False, "blocked": True},
        {"event": "llm_call", "prompt_tokens": 300, "completion_tokens": 5},  # baseline: no cached key
    ]
    log.write_text("\n".join(json.dumps(r) for r in records))
    r = RunResult("agent", 1, "/tmp/x", 0, 1.0)
    apply_usage(r, log)
    assert (r.llm_calls, r.summary_calls, r.prompt_tokens, r.cached_tokens) == (3, 1, 520, 150)
    assert r.per_call_prompt == [100, 300] and r.peak_prompt_tokens == 300
    assert (r.compactions, r.tool_calls, r.tool_errors, r.blocked_calls) == (1, 3, 1, 1)
    assert r.skills_loaded == ["log_debugging"] and r.skill_tools_used == ["log_errors"]


def test_render_markdown_tables() -> None:
    ok = RunResult(
        "agent",
        1,
        "/tmp/a",
        0,
        10.0,
        llm_calls=3,
        prompt_tokens=1000,
        acceptance_passed=18,
        acceptance_total=18,
    )
    bad = RunResult("baseline", 1, "/tmp/b", 1, 5.0, acceptance_passed=1, acceptance_total=18)
    md = render_markdown([bad, ok])
    assert "| agent | 1 | 0 | ✅ | 18/18" in md and "| baseline | 1 | 1 | ❌ | 1/18" in md
    assert "## Summary" in md and "| agent | 1 | 100% |" in md
