"""Coding agent harness with dynamic skill loading and cache-friendly context compaction.

Usage:  python agent.py "<task>"            (runs in the current directory)
        python agent.py --workdir DIR "<task>"
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from compaction import (
    CHARS_PER_TOKEN,
    CompactionConfig,
    CompactionEvent,
    Compactor,
    Message,
    TokenTracker,
)
from skill_manager import SkillManager
from tools import CORE_TOOLS, JSON, ToolContext, ToolError, ToolSpec, validate_args

ROOT = Path(__file__).resolve().parent

SYSTEM_PROMPT = """\
You are a coding agent working in a local project directory. You solve programming tasks
autonomously by calling tools, then report the result.

## Tools
- bash, read_file, write_file, edit_file — always available.
- load_skill(name) — loads detailed instructions (and sometimes extra tools) for one area.
- skill_tool(name, arguments) — calls a tool provided by a loaded skill.

## Skills (load only the ones the task needs, before working in that area)
{skill_index}

## Rules
1. Load skills step by step: call load_skill when you start working in a skill's area (the harness
   suggests relevant skills); don't load skills you don't need yet. Skills contain tools that save
   many steps (e.g. log analysis).
2. Write a short plan (a numbered TODO list); keep it updated in your messages.
3. Prefer read_file/edit_file for code. Use targeted commands (grep -n, head, tail, wc) instead of
   dumping large files or logs; your context window is small.
4. Tool failures come back as "Error: ...". Read the message and fix the call; never repeat an
   identical failing call.
5. Verify your work (run the tests) before finishing.
6. When done, reply with a regular message (no tool call) summarizing what you did.
7. Old context may be compacted by the harness. If you see <context_summary>, trust it and continue."""

_OVERFLOW_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "too many tokens",
    "prompt is too long",
)


# --------------------------------------------------------------------------- config


@dataclass
class Config:
    base_url: str
    api_key: str
    model: str
    headers: dict[str, str]
    context_window: int = 32768
    max_tokens: int = 4096
    temperature: float | None = 0.1  # None => not sent (reasoning models accept only the default)
    token_param: str = "max_tokens"  # newer OpenAI models require "max_completion_tokens"
    extra_body: JSON = field(default_factory=dict)  # merged into every request, e.g. reasoning_effort
    max_turns: int = 200
    request_timeout: int = 600
    max_retries: int = 5
    log_file: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        load_dotenv(ROOT / ".env")
        api_key = os.environ["LLM_API_KEY"]
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        headers.update(json.loads(os.environ.get("LLM_HEADERS") or "{}"))
        return cls(
            base_url=os.environ["LLM_BASE_URL"].rstrip("/"),
            api_key=api_key,
            model=os.environ["LLM_MODEL"],
            headers=headers,
            context_window=int(os.environ.get("LLM_CONTEXT_WINDOW", 32768)),
            max_tokens=int(os.environ.get("LLM_MAX_TOKENS", 4096)),
            temperature=float(t) if (t := os.environ.get("LLM_TEMPERATURE", "0.1").strip()) else None,
            token_param=os.environ.get("LLM_TOKEN_PARAM", "max_tokens").strip() or "max_tokens",
            extra_body=json.loads(os.environ.get("LLM_EXTRA_BODY") or "{}"),
            log_file=os.environ.get("AGENT_LOG_FILE"),
        )


# --------------------------------------------------------------------------- LLM client


class LLMError(Exception):
    pass


class ContextOverflowError(LLMError):
    pass


@dataclass
class LLMReply:
    message: JSON
    usage: JSON
    finish_reason: str


class UsageLog:
    def __init__(self, path: str | None) -> None:
        self.path = path

    def write(self, event: str, **fields: Any) -> None:
        if not self.path:
            return
        record = {"ts": round(time.time(), 3), "event": event, **fields}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


class LLMClient:
    """OpenAI-compatible chat client. Transport errors are retried here, never shown to the model."""

    def __init__(self, cfg: Config, session: requests.Session | None = None) -> None:
        self.cfg = cfg
        self.http = session or requests.Session()

    def chat(
        self,
        messages: list[Message],
        tools: list[JSON],
        tool_choice: str = "auto",
        max_tokens: int | None = None,
    ) -> LLMReply:
        url = f"{self.cfg.base_url}/chat/completions"
        last_error = ""
        attempt = 0
        while attempt <= self.cfg.max_retries:
            payload: JSON = {
                **self.cfg.extra_body,
                "model": self.cfg.model,
                "messages": messages,
                "tools": tools,
                "tool_choice": tool_choice,
                self.cfg.token_param: max_tokens or self.cfg.max_tokens,
            }
            if self.cfg.temperature is not None:
                payload["temperature"] = self.cfg.temperature
            try:
                resp = self.http.post(
                    url, json=payload, headers=self.cfg.headers, timeout=self.cfg.request_timeout
                )
            except (requests.ConnectionError, requests.Timeout) as e:
                last_error = f"{type(e).__name__}: {e}"
            else:
                if resp.status_code == 200:
                    body = resp.json()
                    choice = body["choices"][0]
                    return LLMReply(
                        choice["message"], body.get("usage") or {}, choice.get("finish_reason") or ""
                    )
                text = resp.text[:2000]
                if resp.status_code in (400, 413) and any(m in text.lower() for m in _OVERFLOW_MARKERS):
                    raise ContextOverflowError(text)
                if resp.status_code == 400 and self._adapt(text):
                    continue  # retry immediately with adapted parameters; not counted as an attempt
                if resp.status_code not in (408, 409, 429) and resp.status_code < 500:
                    raise LLMError(f"HTTP {resp.status_code}: {text}")
                last_error = f"HTTP {resp.status_code}: {text[:200]}"
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    time.sleep(min(int(retry_after), 60))
                    attempt += 1
                    continue
            if attempt < self.cfg.max_retries:
                time.sleep(min(2**attempt, 30))
            attempt += 1
        raise LLMError(f"LLM request failed after {self.cfg.max_retries + 1} attempts: {last_error}")

    def _adapt(self, error_text: str) -> bool:
        """Deterministically fix request parameters the model does not support (once each)."""
        try:
            err = json.loads(error_text).get("error") or {}
        except (json.JSONDecodeError, AttributeError):
            return False
        code, param = err.get("code"), err.get("param")
        if code not in ("unsupported_parameter", "unsupported_value"):
            return False
        if param == "max_tokens" and self.cfg.token_param == "max_tokens":
            self.cfg.token_param = "max_completion_tokens"
            return True
        if param == "temperature" and self.cfg.temperature is not None:
            self.cfg.temperature = None
            return True
        return False


def cached_tokens(usage: JSON) -> int:
    details = usage.get("prompt_tokens_details") or {}
    return int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0


# --------------------------------------------------------------------------- loop guard

_MUTATING_TOOLS = {"write_file", "edit_file"}
_VOLATILE = re.compile(r"output_\d+\.txt|\d+\.\d+s\b|0x[0-9a-f]+")


class LoopGuard:
    """Detects the agent repeating itself and escalates from a warning to a hard block.

    Keys are (tool, canonical arguments); results are compared after removing volatile parts
    (spill-file numbers, durations). A blocked call is NOT executed.
      * a mutating call (write_file/edit_file) identical to one that already succeeded within the
        window is blocked: re-applying it is a no-op at best and compounds the change at worst;
      * any call whose last two identical executions returned the same result is blocked:
        a third run cannot produce anything new;
      * otherwise the third identical call gets a warning appended.
    """

    def __init__(self, window: int = 10) -> None:
        self.history: deque[tuple[str, str, bool]] = deque(maxlen=window)  # (key, result_hash, ok)
        self.blocked_in_a_row = 0

    @staticmethod
    def key(name: str, raw_args: str) -> str:
        try:
            canon = json.dumps(json.loads(raw_args or "{}"), sort_keys=True, ensure_ascii=False)
        except json.JSONDecodeError:
            canon = raw_args
        return hashlib.sha1(f"{name}\0{canon}".encode()).hexdigest()

    def check(self, name: str, raw_args: str) -> str | None:
        """Called before execution; returns an error text if the call must be blocked."""
        key = self.key(name, raw_args)
        prior = [(h, ok) for k, h, ok in self.history if k == key]
        reason = None
        if name in _MUTATING_TOOLS and any(ok for _, ok in prior):
            reason = "this exact change was already applied successfully; repeating it cannot help"
        elif len(prior) >= 2 and prior[-1][0] == prior[-2][0]:
            reason = f"this exact call already ran {len(prior)} times with the same result"
        if reason is None:
            self.blocked_in_a_row = 0
            return None
        self.blocked_in_a_row += 1
        extra = (
            " You keep repeating blocked calls: STOP, re-read the relevant file(s) to see their current "
            "state, then write a new plan in your message before the next tool call."
            if self.blocked_in_a_row >= 2
            else ""
        )
        return f"Error: blocked by harness (call NOT executed): {reason}. Do something different.{extra}"

    def record(self, name: str, raw_args: str, result: str, ok: bool) -> str:
        key = self.key(name, raw_args)
        result_hash = hashlib.sha1(_VOLATILE.sub("#", result).encode()).hexdigest()
        repeats = 1 + sum(1 for k, _, _ in self.history if k == key)
        self.history.append((key, result_hash, ok))
        if repeats >= 3:
            return (
                f"{result}\n\n[HARNESS] You made this exact call {repeats} times recently. If the result "
                "does not change, the next identical call will be blocked."
            )
        return result


# --------------------------------------------------------------------------- agent


@dataclass
class AgentResult:
    status: str  # "done" | "max_turns" | "error"
    turns: int
    final_message: str = ""
    compactions: list[CompactionEvent] = field(default_factory=list)


class Agent:
    def __init__(
        self, cfg: Config, llm: LLMClient, skills: SkillManager, ctx: ToolContext, log: UsageLog | None = None
    ) -> None:
        self.cfg, self.llm, self.skills, self.ctx = cfg, llm, skills, ctx
        self.log = log or UsageLog(cfg.log_file)
        specs = [*CORE_TOOLS, *skills.meta_tools()]
        self.tools: dict[str, ToolSpec] = {t.name: t for t in specs}
        # Built once: byte-identical system prompt and tools for every request => stable cache prefix.
        self.tool_schemas: list[JSON] = [t.schema() for t in specs]
        self.system_prompt = SYSTEM_PROMPT.format(skill_index=skills.index_text())
        self.tracker = TokenTracker(overhead_chars=len(json.dumps(self.tool_schemas, ensure_ascii=False)))
        self.compactor = Compactor(
            CompactionConfig(context_window=cfg.context_window, reserve_tokens=cfg.max_tokens),
            self.tracker,
            summarize=self._summarize,
            pinned=skills.pinned_context,
        )
        self.loop_guard = LoopGuard()

    # ------------------------------------------------------------------ LLM plumbing

    def _summarize(self, messages: list[Message]) -> str:
        # Same system prompt + tools + prefix as the main loop => the request reuses the KV cache.
        reply = self.llm.chat(messages, self.tool_schemas, tool_choice="none")
        self._log_call("summary_call", reply, len(messages))
        return str(reply.message.get("content") or "")

    def _log_call(self, event: str, reply: LLMReply, n_messages: int) -> None:
        self.log.write(
            event,
            prompt_tokens=int(reply.usage.get("prompt_tokens") or 0),
            completion_tokens=int(reply.usage.get("completion_tokens") or 0),
            cached_tokens=cached_tokens(reply.usage),
            n_messages=n_messages,
            finish_reason=reply.finish_reason,
        )

    def _compact(self, messages: list[Message], force: bool, events: list[CompactionEvent]) -> list[Message]:
        new, event = self.compactor.maybe_compact(messages, force=force)
        if event:
            events.append(event)
            self.log.write("compaction", **vars(event))
            self.skills.sync_in_context(new)  # elided skill bodies can be loaded in full again
            print(
                f"\n🗜️  Compaction ({event.kind}): ~{event.tokens_before} -> ~{event.tokens_after} tokens, "
                f"{event.messages_before} -> {event.messages_after} messages"
                + (f" [summary failed: {event.error}]" if event.error else "")
            )
        return new

    def _call_llm(
        self, messages: list[Message], events: list[CompactionEvent]
    ) -> tuple[list[Message], LLMReply]:
        messages = self._compact(messages, force=False, events=events)
        for _ in range(3):
            try:
                reply = self.llm.chat(messages, self.tool_schemas)
            except ContextOverflowError:
                # Deterministic recovery: the model never sees this error.
                compacted = self._compact(messages, force=True, events=events)
                if compacted == messages:
                    raise LLMError("context overflow and nothing left to compact") from None
                messages = compacted
                continue
            self._log_call("llm_call", reply, len(messages))
            self.tracker.observe(int(reply.usage.get("prompt_tokens") or 0), messages)
            return messages, reply
        raise LLMError("context overflow persists after forced compaction")

    # ------------------------------------------------------------------ tools

    def dispatch(self, name: str, raw_args: str) -> tuple[str, bool]:
        """Execute one tool call. Returns (result_text, ok). Never raises."""
        try:
            args = json.loads(raw_args or "{}")
        except json.JSONDecodeError as e:
            return (
                f"Error: tool arguments are not valid JSON ({e}). If you were writing a large file, "
                "it may have been cut off: split it into several smaller write_file/edit_file calls.",
                False,
            )
        tool = self.tools.get(name)
        if tool is None and self.skills.owner_of(name):
            # Lenient: the model called a skill tool directly instead of via skill_tool.
            tool, args = self.tools["skill_tool"], {"name": name, "arguments": args}
        if name == "skill_tool" and isinstance(args, dict) and isinstance(args.get("arguments"), str):
            with contextlib.suppress(json.JSONDecodeError):  # lenient: nested args as a JSON string
                args["arguments"] = json.loads(args["arguments"] or "{}")
        if tool is None:
            return f"Error: unknown tool '{name}'. Available tools: {', '.join(self.tools)}", False
        problems = validate_args(tool.parameters, args)
        if problems:
            return f"Error: invalid arguments for {name}: {'; '.join(problems)}", False
        try:
            return tool.fn(self.ctx, **args), True
        except ToolError as e:
            return f"Error: {e}", False
        except Exception as e:  # a bug in a tool must not kill the session
            return f"Error: internal error in tool {name}: {type(e).__name__}: {e}", False

    # ------------------------------------------------------------------ main loop

    def initial_messages(self, task: str) -> list[Message]:
        suggested = self.skills.suggest(task)
        if suggested:
            # Part of the first user message => fixed for the whole session, cache-safe.
            task += (
                f"\n\n[HARNESS] Skills matching this task: {', '.join(suggested)}. "
                "Load them with load_skill before starting work in their areas."
            )
        return [{"role": "system", "content": self.system_prompt}, {"role": "user", "content": task}]

    def run(self, task: str) -> AgentResult:
        messages = self.initial_messages(task)
        events: list[CompactionEvent] = []
        empty_replies = 0
        for turn in range(1, self.cfg.max_turns + 1):
            print(f"\n{'=' * 60}\n🔄 Turn {turn}\n{'=' * 60}")
            messages, reply = self._call_llm(messages, events)
            content = (reply.message.get("content") or "").strip()
            tool_calls = reply.message.get("tool_calls") or []
            if content:
                print(f"\n🤖 {content}")

            if not tool_calls:
                if reply.finish_reason == "length":
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": "[HARNESS] Your reply was cut off (max_tokens). Continue.",
                        }
                    )
                    continue
                if not content and empty_replies == 0:
                    empty_replies += 1
                    messages.append({"role": "assistant", "content": ""})
                    messages.append(
                        {"role": "user", "content": "[HARNESS] Empty reply. Continue the task or summarize."}
                    )
                    continue
                print("✅ Agent finished")
                return AgentResult("done", turn, content, events)

            # One assistant message carrying ALL parallel tool calls, then one result per call.
            calls: list[JSON] = []
            for i, tc in enumerate(tool_calls):
                fn = tc.get("function") or {}
                calls.append(
                    {
                        "id": tc.get("id") or f"call_{turn}_{i}",
                        "type": "function",
                        "function": {"name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}"},
                    }
                )
            messages.append({"role": "assistant", "content": content or None, "tool_calls": calls})
            for call in calls:
                name, raw_args = call["function"]["name"], call["function"]["arguments"]
                print(f"🔧 {name}({raw_args[:300]}{'...' if len(raw_args) > 300 else ''})")
                blocked = self.loop_guard.check(name, raw_args)
                if blocked:
                    result, ok = blocked, False
                else:
                    result, ok = self.dispatch(name, raw_args)
                    result = self.loop_guard.record(name, raw_args, result, ok)
                    if ok:
                        hint = self.skills.hint_for_call(name, _json_object(raw_args), result)
                        if hint:  # appended to the newest tool result => cache-safe
                            result += "\n\n" + hint
                self.log.write(
                    "tool",
                    name=name,
                    ok=ok,
                    blocked=bool(blocked),
                    detail=_tool_detail(name, raw_args),
                    result_chars=len(result),
                )
                print(f"   → {result[:500]}{'...' if len(result) > 500 else ''}")
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        print(f"\n⚠️  Max turns ({self.cfg.max_turns}) reached. Stopping.")
        return AgentResult("max_turns", self.cfg.max_turns, "", events)


def _json_object(raw_args: str) -> dict[str, Any]:
    try:
        value = json.loads(raw_args or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _tool_detail(name: str, raw_args: str) -> str | None:
    """For the usage log: which skill was loaded / which skill tool was called."""
    if name not in ("load_skill", "skill_tool"):
        return None
    try:
        value = json.loads(raw_args or "{}").get("name")
    except (json.JSONDecodeError, AttributeError):
        return None
    return str(value) if value else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("task", nargs="*")
    parser.add_argument("--workdir", default=".")
    parser.add_argument("--max-turns", type=int, default=None)
    ns = parser.parse_args(argv)
    task = " ".join(ns.task).strip()
    if not task:
        print("No task provided. Exiting.")
        return 1
    cfg = Config.from_env()
    if ns.max_turns:
        cfg.max_turns = ns.max_turns
    ctx = ToolContext(
        workdir=Path(ns.workdir).resolve(),
        output_dir=Path(tempfile.mkdtemp(prefix="agent_outputs_")),
        # One tool result may take at most ~12% of the window (and never more than 8000 chars).
        max_output_chars=min(8000, int(cfg.context_window * 0.12 * CHARS_PER_TOKEN)),
    )
    agent = Agent(cfg, LLMClient(cfg), SkillManager(ROOT / "skills"), ctx)
    try:
        result = agent.run(task)
    except LLMError as e:
        agent.log.write("fatal", error=str(e)[:500])
        print(f"\n❌ LLM error: {e}")
        return 2
    agent.log.write("finish", status=result.status, turns=result.turns, compactions=len(result.compactions))
    return 0 if result.status == "done" else 3


if __name__ == "__main__":
    sys.exit(main())
