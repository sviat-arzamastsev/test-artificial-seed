"""Shared fixtures: a scripted fake LLM (no network) and helpers to build an Agent."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import Agent, Config, LLMReply  # noqa: E402
from skill_manager import SkillManager  # noqa: E402
from tools import ToolContext  # noqa: E402

Message = dict[str, Any]


def tool_call(call_id: str, name: str, args: dict[str, Any] | None = None, raw: str | None = None) -> Message:
    arguments = raw if raw is not None else json.dumps(args or {})
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class FakeLLM:
    """Replays scripted assistant turns and records every request it receives.

    `script` items are lists of tool calls (one assistant turn); when the script is exhausted the
    model answers with a final text message. Summarization requests (tool_choice="none") get
    `summary_text` (or raise `summary_error` if set).
    """

    def __init__(self, script: list[list[Message]], summary_text: str = "## Task\nsummary") -> None:
        self.script = list(script)
        self.summary_text = summary_text
        self.summary_error: Exception | None = None
        self.requests: list[dict[str, Any]] = []

    def chat(
        self,
        messages: list[Message],
        tools: list[Message],
        tool_choice: str = "auto",
        max_tokens: int | None = None,
    ) -> LLMReply:
        self.requests.append(
            {
                "system": json.dumps(messages[0]),
                "tools": json.dumps(tools),
                "tool_choice": tool_choice,
                "messages": [json.dumps(m, sort_keys=True) for m in messages],
                "raw": messages,
            }
        )
        usage = {"prompt_tokens": len(json.dumps(messages) + json.dumps(tools)) // 4, "completion_tokens": 10}
        if tool_choice == "none":
            if self.summary_error:
                raise self.summary_error
            return LLMReply({"content": self.summary_text}, usage, "stop")
        if self.script:
            return LLMReply({"content": "working", "tool_calls": self.script.pop(0)}, usage, "tool_calls")
        return LLMReply({"content": "All done."}, usage, "stop")

    @property
    def main_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["tool_choice"] == "auto"]


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    d = tmp_path / "project"
    d.mkdir()
    (d / "app.py").write_text("def add(a, b):\n    return a + b\n")
    return d


@pytest.fixture
def ctx(workdir: Path, tmp_path: Path) -> ToolContext:
    return ToolContext(workdir=workdir, output_dir=tmp_path / "spill", max_output_chars=4000)


@pytest.fixture
def make_agent(ctx: ToolContext) -> Callable[..., tuple[Agent, FakeLLM]]:
    def _make(
        script: list[list[Message]], context_window: int = 40000, **llm_kwargs: Any
    ) -> tuple[Agent, FakeLLM]:
        cfg = Config("http://fake", "key", "model", {}, context_window=context_window, max_tokens=1000)
        llm = FakeLLM(script, **llm_kwargs)
        agent = Agent(cfg, llm, SkillManager(ROOT / "skills"), ctx)  # type: ignore[arg-type]
        return agent, llm

    return _make
