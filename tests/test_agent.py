from __future__ import annotations

import json
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import requests
from conftest import FakeLLM, tool_call

from agent import Agent, Config, ContextOverflowError, LLMClient, LLMReply, LoopGuard
from compaction import validate_messages

MakeAgent = Callable[..., tuple[Agent, FakeLLM]]


def tool_results(llm: FakeLLM) -> list[str]:
    last = llm.main_requests[-1]["raw"]
    return [m["content"] for m in last if m["role"] == "tool"]


# ------------------------------------------------------------------ cache-prefix invariants


def test_system_prompt_and_tools_are_byte_identical(make_agent: MakeAgent) -> None:
    script = [[tool_call(f"c{i}", "bash", {"command": f"echo {i}"})] for i in range(5)]
    agent, llm = make_agent(script)
    assert agent.run("do it").status == "done"
    assert len({r["system"] for r in llm.requests}) == 1
    assert len({r["tools"] for r in llm.requests}) == 1


def test_messages_are_append_only_without_compaction(make_agent: MakeAgent) -> None:
    script = [[tool_call(f"c{i}", "read_file", {"path": "app.py"})] for i in range(4)]
    agent, llm = make_agent(script)
    agent.run("do it")
    reqs = llm.main_requests
    for prev, cur in pairwise(reqs):
        assert cur["messages"][: len(prev["messages"])] == prev["messages"]


def test_prefix_breaks_only_at_compaction_events(make_agent: MakeAgent, workdir: Path) -> None:
    (workdir / "big.txt").write_text("z" * 3500)
    script = [[tool_call(f"c{i}", "bash", {"command": f"cat big.txt; echo {i}"})] for i in range(30)]
    agent, llm = make_agent(script, context_window=12_000)
    result = agent.run("do it")
    reqs = llm.main_requests
    breaks = sum(1 for a, b in pairwise(reqs) if b["messages"][: len(a["messages"])] != a["messages"])
    assert result.compactions and breaks == len(result.compactions)
    for r in reqs:
        assert validate_messages(r["raw"]) == []


def test_summary_request_reuses_the_cached_prefix(make_agent: MakeAgent, workdir: Path) -> None:
    (workdir / "big.txt").write_text("z" * 3500)
    script = [[tool_call(f"c{i}", "bash", {"command": f"cat big.txt; echo {i}"})] for i in range(30)]
    agent, llm = make_agent(script, context_window=12_000)
    agent.run("do it")
    for i, r in enumerate(llm.requests):
        if r["tool_choice"] == "none" and llm.requests[i - 1]["tool_choice"] == "auto":
            prev = llm.requests[i - 1]["messages"]
            assert r["messages"][: len(prev)] == prev


# ------------------------------------------------------------------ message protocol


def test_parallel_tool_calls_share_one_assistant_message(make_agent: MakeAgent) -> None:
    script = [[tool_call("a", "bash", {"command": "echo 1"}), tool_call("b", "bash", {"command": "echo 2"})]]
    agent, llm = make_agent(script)
    agent.run("do it")
    msgs = llm.main_requests[-1]["raw"]
    assistants = [m for m in msgs if m["role"] == "assistant"]
    assert len(assistants) == 1 and [c["id"] for c in assistants[0]["tool_calls"]] == ["a", "b"]
    assert [m["tool_call_id"] for m in msgs if m["role"] == "tool"] == ["a", "b"]


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (tool_call("x", "bash", raw='{"command": "unterminated'), "not valid JSON"),
        (tool_call("x", "nope", {}), "unknown tool 'nope'"),
        (tool_call("x", "read_file", {"pth": "a"}), "missing required argument 'path'"),
        (tool_call("x", "read_file", {"path": "missing.py"}), "file not found"),
    ],
)
def test_model_fixable_errors_are_returned_as_tool_results(
    make_agent: MakeAgent, call: dict[str, Any], expected: str
) -> None:
    agent, llm = make_agent([[call]])
    assert agent.run("do it").status == "done"
    assert expected in tool_results(llm)[0] and tool_results(llm)[0].startswith("Error:")


def test_skill_tool_called_directly_by_name_is_routed(make_agent: MakeAgent) -> None:
    agent, llm = make_agent([[tool_call("x", "find_symbol", {"name": "add"})]])
    agent.run("do it")
    assert "definitions (1)" in tool_results(llm)[0]


def test_skill_tool_with_string_arguments(make_agent: MakeAgent) -> None:
    agent, llm = make_agent(
        [[tool_call("x", "skill_tool", {"name": "find_symbol", "arguments": '{"name": "add"}'})]]
    )
    agent.run("do it")
    assert "definitions (1)" in tool_results(llm)[0]


def test_skill_suggestions_are_part_of_the_first_message(make_agent: MakeAgent) -> None:
    agent, llm = make_agent([])
    agent.run("Fix the failing pytest tests and commit to git")
    first_user = llm.requests[0]["raw"][1]["content"]
    assert "Skills matching this task:" in first_user
    assert "pytest_testing" in first_user and "git_workflow" in first_user


# ------------------------------------------------------------------ loop guard


def test_repeated_successful_edit_is_blocked_not_executed(make_agent: MakeAgent, workdir: Path) -> None:
    edit = {"path": "app.py", "old_string": "a + b", "new_string": "(a + b)"}
    agent, llm = make_agent([[tool_call("e1", "edit_file", edit)], [tool_call("e2", "edit_file", edit)]])
    agent.run("do it")
    results = tool_results(llm)
    assert results[0].startswith("Edited")
    assert results[1].startswith("Error: blocked by harness")
    assert (workdir / "app.py").read_text().count("(a + b)") == 1  # applied once, not twice


def test_third_identical_call_with_same_result_is_blocked(make_agent: MakeAgent) -> None:
    script = [[tool_call(f"c{i}", "bash", {"command": "echo same"})] for i in range(4)]
    agent, llm = make_agent(script)
    agent.run("do it")
    results = tool_results(llm)
    assert results[0].startswith("Exit code: 0")
    assert "[HARNESS]" not in results[1]
    assert results[2].startswith("Error: blocked by harness")
    assert "STOP, re-read" in results[3]  # escalation on repeated blocked calls


def test_repeating_a_call_whose_result_changes_is_allowed() -> None:
    guard = LoopGuard()
    for i in range(3):
        assert guard.check("bash", '{"command": "pytest"}') is None
        guard.record("bash", '{"command": "pytest"}', f"{i} failed", ok=True)
    assert guard.check("bash", '{"command": "pytest"}') is None


def test_loop_guard_ignores_volatile_output_and_arg_formatting() -> None:
    guard = LoopGuard()
    guard.record("bash", '{"command": "x"}', "saved to output_0001.txt in 0.12s", ok=True)
    guard.record("bash", '{ "command":"x" }', "saved to output_0002.txt in 0.31s", ok=True)
    assert guard.check("bash", '{"command": "x"}') is not None


# ------------------------------------------------------------------ deterministic infra handling


class FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body
        self.text = json.dumps(body)
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._body


class FakeSession:
    def __init__(self, responses: list[FakeResponse | Exception]) -> None:
        self.responses = responses
        self.payloads: list[dict[str, Any]] = []

    def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: int) -> FakeResponse:
        self.payloads.append(json)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


OK = FakeResponse(200, {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}})


def client(responses: list[FakeResponse | Exception]) -> tuple[LLMClient, FakeSession]:
    cfg = Config("http://x", "k", "m", {}, max_retries=2)
    session = FakeSession(responses)
    return LLMClient(cfg, session), session  # type: ignore[arg-type]


def test_client_adapts_unsupported_parameters() -> None:
    def unsupported(param: str, code: str) -> FakeResponse:
        return FakeResponse(400, {"error": {"code": code, "param": param, "message": "unsupported"}})

    llm, session = client(
        [
            unsupported("max_tokens", "unsupported_parameter"),
            unsupported("temperature", "unsupported_value"),
            OK,
        ]
    )
    assert llm.chat([], []).message["content"] == "hi"
    assert "max_tokens" in session.payloads[0] and "max_completion_tokens" in session.payloads[2]
    assert "temperature" not in session.payloads[2]


def test_client_retries_transient_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent.time.sleep", lambda _: None)
    llm, session = client([requests.ConnectionError("down"), FakeResponse(503, {}), OK])
    assert llm.chat([], []).message["content"] == "hi"
    assert len(session.payloads) == 3


def test_client_raises_overflow_for_context_errors() -> None:
    llm, _ = client([FakeResponse(400, {"error": {"message": "maximum context length is 128000 tokens"}})])
    with pytest.raises(ContextOverflowError):
        llm.chat([], [])


def test_context_overflow_triggers_forced_compaction(make_agent: MakeAgent, workdir: Path) -> None:
    (workdir / "big.txt").write_text("z" * 3000)
    script = [[tool_call(f"c{i}", "bash", {"command": f"cat big.txt; echo {i}"})] for i in range(6)]
    agent, llm = make_agent(script)
    original = llm.chat
    overflowed = {"done": False}

    def chat(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
        max_tokens: int | None = None,
    ) -> LLMReply:
        if tool_choice == "auto" and len(messages) > 10 and not overflowed["done"]:
            overflowed["done"] = True
            raise ContextOverflowError("maximum context length")
        return original(messages, tools, tool_choice, max_tokens)

    llm.chat = chat  # type: ignore[method-assign]
    result = agent.run("do it")
    assert result.status == "done" and overflowed["done"]
    assert result.compactions  # the model never saw the overflow; the harness compacted instead


def test_just_in_time_skill_hint_is_appended_to_the_tool_result(make_agent: MakeAgent, workdir: Path) -> None:
    (workdir / "server.log").write_text("ERROR boom\n")
    script = [
        [tool_call("a", "bash", {"command": "tail server.log"})],
        [tool_call("b", "bash", {"command": "wc -l server.log"})],
    ]
    agent, llm = make_agent(script)
    agent.run("look around")
    results = tool_results(llm)
    assert "Relevant skill available: 'log_debugging'" in results[0]
    assert "Relevant skill available" not in results[1]  # hinted once
    reqs = llm.main_requests
    assert all(b["messages"][: len(a["messages"])] == a["messages"] for a, b in pairwise(reqs))
