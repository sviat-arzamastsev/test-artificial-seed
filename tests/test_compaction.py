from __future__ import annotations

import json
from typing import Any

import pytest

from compaction import (
    SUMMARY_INSTRUCTION,
    CompactionConfig,
    Compactor,
    TokenTracker,
    append_user,
    build_compacted,
    elide_old_outputs,
    split_turns,
    validate_messages,
)

Message = dict[str, Any]


def turn(i: int, output: str = "ok", name: str = "bash", args: dict[str, Any] | None = None) -> list[Message]:
    call = {
        "id": f"c{i}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {"command": f"cmd {i}"})},
    }
    return [
        {"role": "assistant", "content": f"step {i}", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": output},
    ]


def conversation(n_turns: int, output_chars: int = 2000) -> list[Message]:
    msgs: list[Message] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "TASK"}]
    for i in range(n_turns):
        msgs += turn(i, f"line {i}\n" + "x" * output_chars)
    return msgs


class Recorder:
    def __init__(self, text: str = "## Task\nsummary", error: Exception | None = None) -> None:
        self.text, self.error = text, error
        self.calls: list[list[Message]] = []

    def __call__(self, messages: list[Message]) -> str:
        self.calls.append(messages)
        if self.error:
            raise self.error
        return self.text


def compactor(window: int = 10_000, summarize: Recorder | None = None, **cfg: Any) -> Compactor:
    return Compactor(
        CompactionConfig(context_window=window, reserve_tokens=1000, **cfg),
        TokenTracker(),
        summarize=summarize or Recorder(),
        pinned=lambda: "",
    )


# ------------------------------------------------------------------ token tracker


def test_tracker_calibrates_on_real_usage() -> None:
    t = TokenTracker()
    msgs: list[Message] = [{"role": "user", "content": "x" * 4000}]
    t.observe(prompt_tokens=1000, messages=msgs)
    assert 3.9 < t.chars_per_token < 4.2
    assert t.estimate(msgs) == 1000  # anchored
    assert t.estimate([*msgs, {"role": "user", "content": "y" * 400}]) > 1000


def test_tracker_resets_after_compaction() -> None:
    t = TokenTracker()
    t.observe(5000, [{"role": "user", "content": "x" * 100}])
    t.reset()
    assert t.estimate([{"role": "user", "content": "x" * 100}]) < 100


# ------------------------------------------------------------------ structure helpers


def test_split_turns_groups_tool_results() -> None:
    turns = split_turns(conversation(3))
    assert [len(t) for t in turns] == [2, 2, 2]


def test_validate_messages_detects_violations() -> None:
    ok = conversation(2)
    assert validate_messages(ok) == []
    assert "two consecutive user" in " ".join(
        validate_messages([*ok[:2], {"role": "user", "content": "again"}])
    )
    assert validate_messages(ok[:-1])  # tool call without result
    assert validate_messages([ok[0], ok[1], ok[3]])  # orphan tool result


def test_append_user_merges_instead_of_two_users() -> None:
    msgs: list[Message] = [{"role": "system", "content": "s"}, {"role": "user", "content": "a"}]
    merged = append_user(msgs, "b")
    assert len(merged) == 2 and merged[1]["content"] == "a\n\nb"
    assert msgs[1]["content"] == "a"  # input not mutated


# ------------------------------------------------------------------ elision


def test_elision_keeps_recent_turns_and_pairing() -> None:
    msgs = conversation(10)
    elided = elide_old_outputs(msgs, keep_recent_turns=3, min_chars=400)
    assert validate_messages(elided) == []
    tool_msgs = [m for m in elided if m["role"] == "tool"]
    assert all(m["content"].startswith("[elided") for m in tool_msgs[:-3])
    assert not any(m["content"].startswith("[elided") for m in tool_msgs[-3:])


def test_elision_of_write_file_args_keeps_valid_json() -> None:
    msgs: list[Message] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "t"},
        *turn(0, "Wrote", "write_file", {"path": "a.py", "content": "z" * 1000}),
        *turn(1),
    ]
    elided = elide_old_outputs(msgs, keep_recent_turns=1, min_chars=400)
    args = json.loads(elided[2]["tool_calls"][0]["function"]["arguments"])
    assert args["path"] == "a.py" and args["content"].startswith("[elided 1000 chars")


def test_skill_instructions_get_a_reload_stub() -> None:
    msgs = conversation(0)
    msgs += turn(
        0, "# Skill loaded: log_debugging\n\n" + "rules " * 200, "load_skill", {"name": "log_debugging"}
    )
    msgs += turn(1)
    elided = elide_old_outputs(msgs, keep_recent_turns=1, min_chars=400)
    assert "load_skill('log_debugging') again" in elided[3]["content"]


def test_small_elision_is_skipped_to_protect_the_cache() -> None:
    # Above the elide threshold, but old outputs are tiny: eliding would gain almost nothing.
    msgs = conversation(30, output_chars=380)
    c = compactor(window=10_000)
    new, event = c.maybe_compact(msgs)
    assert event is None and new is msgs


def test_elision_cooldown_requires_growth_or_calls() -> None:
    c = compactor(window=20_000)
    msgs = conversation(20, output_chars=1500)  # above the elide threshold, lots to elide
    before = c.tracker.estimate(msgs)
    # Just compacted and barely grown since: rewriting history again is not allowed yet.
    c._calls_since_compaction, c._tokens_after_last = 0, before - 100
    _, event = c.maybe_compact(msgs)
    assert event is None
    # Enough calls passed: the same elision is now worth it.
    c._calls_since_compaction = 10
    _, event = c.maybe_compact(msgs)
    assert event is not None and event.kind == "elide"
    # Or: the context grew a lot since the last compaction.
    c._calls_since_compaction, c._tokens_after_last = 0, 0
    _, event = c.maybe_compact(msgs)
    assert event is not None and event.kind == "elide"


# ------------------------------------------------------------------ summarization


def test_summarize_produces_valid_compact_conversation() -> None:
    rec = Recorder()
    c = compactor(window=10_000, summarize=rec)
    msgs = conversation(12, output_chars=1800)  # above the summarize threshold, still fits the window
    new, event = c.maybe_compact(msgs)
    assert event is not None and event.kind == "summarize"
    assert validate_messages(new) == []
    assert new[1]["content"].startswith("TASK") and "<context_summary>" in new[1]["content"]
    assert event.tokens_after < event.tokens_before
    # The summarizer saw the unmodified prefix + one instruction (=> KV-cache hit).
    assert rec.calls[0][: len(msgs)] == msgs and rec.calls[0][-1]["content"] == SUMMARY_INSTRUCTION


def test_summary_instruction_is_merged_when_last_message_is_user() -> None:
    rec = Recorder()
    c = compactor(window=10_000, summarize=rec)
    msgs = [
        *conversation(25),
        {"role": "assistant", "content": "cut"},
        {"role": "user", "content": "[HARNESS] Continue."},
    ]
    c.maybe_compact(msgs)
    sent = rec.calls[0]
    assert validate_messages(sent) == []
    assert sent[-1]["content"].endswith(SUMMARY_INSTRUCTION)


def test_repeated_summaries_do_not_nest() -> None:
    c = compactor(window=10_000)
    msgs = conversation(25)
    for round_ in range(3):
        msgs, _ = c.maybe_compact(msgs, force=True)
        c._calls_since_summary = 99  # allow the next summary
        msgs += turn(100 + round_, "y" * 6000) + turn(200 + round_, "y" * 6000)
    head = msgs[1]["content"]
    assert head.count("<context_summary>") == 1 and head.startswith("TASK")


def test_summary_failure_falls_back_and_records_error() -> None:
    c = compactor(window=10_000, summarize=Recorder(error=RuntimeError("HTTP 500")))
    new, event = c.maybe_compact(conversation(25))
    assert event is not None and event.kind == "fallback"
    assert event.error and "HTTP 500" in event.error
    assert "Actions taken" in new[1]["content"] and validate_messages(new) == []


def test_nothing_old_to_drop_truncates_the_last_turn() -> None:
    msgs = conversation(0) + turn(0, "x" * 60_000)  # one giant turn, nothing to summarize
    new, event = compactor(window=10_000).maybe_compact(msgs, force=True)
    assert event is not None and event.kind in ("elide", "truncate")
    assert len(new[-1]["content"]) < 60_000 and validate_messages(new) == []


def test_no_event_when_nothing_changes() -> None:
    msgs = conversation(0) + turn(0, "short")
    new, event = compactor(window=10_000).maybe_compact(msgs, force=True)
    assert event is None and new == msgs


@pytest.mark.parametrize("leading_users", [1, 2])
def test_build_compacted_folds_leading_user_messages(leading_users: int) -> None:
    recent = [[{"role": "user", "content": f"u{i}"}] for i in range(leading_users)] + [turn(9)]
    new = build_compacted(conversation(0), "TASK", recent, "S", "")
    assert validate_messages(new) == []
    assert new[2]["role"] == "assistant"
