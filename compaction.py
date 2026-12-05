"""Context accounting and compaction.

Three layers, cheapest first:

0. Ingestion clipping (tools.ToolContext.clip): huge tool outputs never enter the context in
   full. Happens *before* a message is appended, so it never breaks the cache prefix.
1. Elision (no LLM call): old tool outputs and big `write_file`/`edit_file` arguments (outside the
   last `keep_recent_turns` turns) are replaced by short stubs. Every elision rewrites history and
   therefore invalidates the KV cache from the first changed message on, so it is rate-limited:
   it runs only if it frees at least `elide_min_gain_ratio` of the window AND either the context
   grew by `elide_min_growth_ratio` or `elide_cooldown_calls` calls passed since the last compaction.
2. Summarization (one LLM call): when the context passes `summarize_ratio`, the older part of the
   conversation is replaced by a structured summary. The summarizer request is the current
   conversation + one instruction merged into/appended at the end, so it reuses the cached prefix.
   The result is [system, task + summary + pinned skills, recent turns], a new stable prefix.

Invariants (see AGENTS.md): compaction cuts only at turn boundaries, so an assistant message with
`tool_calls` always keeps all of its `tool` results; no two `user` messages in a row.
All token numbers come from one source: `TokenTracker` (calibrated on real server usage).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

Message = dict[str, Any]

CHARS_PER_TOKEN = 3.0  # initial, deliberately pessimistic guess; TokenTracker calibrates it

SUMMARY_INSTRUCTION = """\
[HARNESS] Context compaction: older messages are about to be removed from your context.
Write a summary that lets you continue the task without them. Do NOT call tools.
Use exactly these sections:
## Task — the user's goal and hard requirements, in your own words
## Done — what has been completed (files created/changed, with paths)
## Key facts — root causes found, important file paths, function names, commands, exact errors
## Current state — what is failing or unfinished right now
## Next steps — an ordered TODO list
Be specific and concise (max ~600 words)."""

HEAD_LEN = 2  # [system, original user task] are never compacted away
SKILL_RESULT_PREFIX = "# Skill loaded:"  # must match SkillManager.render()
_ELIDABLE_ARGS = {"write_file": "content", "edit_file": "new_string"}


def _chars(obj: object) -> int:
    return len(obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False))


# --------------------------------------------------------------------------- config & events


@dataclass
class CompactionConfig:
    context_window: int = 32768
    reserve_tokens: int = 4096  # room for the model's reply
    elide_ratio: float = 0.55  # consider elision above this share of the usable window
    summarize_ratio: float = 0.75  # summarize above this share
    recent_budget_ratio: float = 0.30  # max share of the window kept verbatim after summarizing
    keep_recent_turns: int = 8
    elide_min_chars: int = 400  # tool outputs/args shorter than this are never elided
    elide_min_gain_ratio: float = 0.08  # an elision must free >= 8% of the usable window...
    elide_min_growth_ratio: float = 0.10  # ...and the context must have grown >= 10% since the last one
    elide_cooldown_calls: int = 6  # ...or that many LLM calls passed since the last compaction
    min_calls_between_summaries: int = 3  # anti-thrash for LLM summaries

    @property
    def usable(self) -> int:
        # Cap the reply reserve so a small (possibly simulated) window is not mostly reserve.
        return self.context_window - min(self.reserve_tokens, int(self.context_window * 0.15))


@dataclass
class CompactionEvent:
    kind: str  # "elide" | "summarize" | "fallback" | "truncate"
    tokens_before: int
    tokens_after: int
    messages_before: int
    messages_after: int
    error: str | None = None  # why the LLM summary failed (kind == "fallback")


# --------------------------------------------------------------------------- token accounting


class TokenTracker:
    """The single source of token numbers for the harness.

    `estimate()` is anchored on the last real `usage.prompt_tokens` from the server; messages added
    after the anchor (and everything right after a compaction, when the anchor is invalid) are
    counted from characters with a chars-per-token ratio calibrated on the server's real numbers.
    """

    def __init__(self, overhead_chars: int = 0) -> None:
        self.overhead_chars = overhead_chars  # tools schema etc., not part of `messages`
        self.chars_per_token = CHARS_PER_TOKEN
        self._anchor_tokens: int | None = None
        self._anchor_len = 0

    def count(self, obj: object) -> int:
        """Tokens of any message / list of messages / string (calibrated)."""
        return int(_chars(obj) / self.chars_per_token) + 1

    def observe(self, prompt_tokens: int, messages: list[Message]) -> None:
        if prompt_tokens <= 0:
            return
        chars = self.overhead_chars + sum(_chars(m) for m in messages)
        self.chars_per_token = min(max(chars / prompt_tokens, 2.0), 6.0)
        self._anchor_tokens, self._anchor_len = prompt_tokens, len(messages)

    def reset(self) -> None:
        self._anchor_tokens = None

    def estimate(self, messages: list[Message]) -> int:
        if self._anchor_tokens is not None and len(messages) >= self._anchor_len:
            return self._anchor_tokens + sum(self.count(m) for m in messages[self._anchor_len :])
        return int((self.overhead_chars + sum(_chars(m) for m in messages)) / self.chars_per_token) + 1


# --------------------------------------------------------------------------- message structure


def split_turns(messages: list[Message]) -> list[list[Message]]:
    """Group messages after the head into turns: an assistant message plus its tool results,
    or a standalone user message."""
    turns: list[list[Message]] = []
    for msg in messages[HEAD_LEN:]:
        if msg["role"] == "tool" and turns:
            turns[-1].append(msg)
        else:
            turns.append([msg])
    return turns


def _flatten(turns: list[list[Message]]) -> list[Message]:
    return [m for t in turns for m in t]


def validate_messages(messages: list[Message]) -> list[str]:
    """Check the protocol invariants from AGENTS.md. Returns a list of violations (empty == ok)."""
    problems: list[str] = []
    if len(messages) < 2 or messages[0]["role"] != "system" or messages[1]["role"] != "user":
        problems.append("conversation must start with [system, user]")
    pending: list[str] = []
    prev_role = ""
    for i, msg in enumerate(messages):
        role = msg["role"]
        if role == "tool":
            if not pending or msg.get("tool_call_id") != pending[0]:
                problems.append(f"message {i}: tool result without a matching pending tool call")
            else:
                pending.pop(0)
        else:
            if pending:
                problems.append(f"message {i}: tool calls {pending} have no results")
                pending = []
            if role == "user" and prev_role == "user":
                problems.append(f"message {i}: two consecutive user messages")
            if role == "assistant":
                pending = [c["id"] for c in msg.get("tool_calls") or []]
        prev_role = role
    if pending:
        problems.append(f"tool calls {pending} at the end have no results")
    return problems


def append_user(messages: list[Message], text: str) -> list[Message]:
    """Append a user message without creating two consecutive user messages (merge instead)."""
    if messages and messages[-1]["role"] == "user":
        merged = dict(messages[-1])
        merged["content"] = f"{merged.get('content') or ''}\n\n{text}"
        return [*messages[:-1], merged]
    return [*messages, {"role": "user", "content": text}]


# --------------------------------------------------------------------------- layer 1: elision


def _elide_message(msg: Message, min_chars: int) -> Message | None:
    """Return an elided copy, or None if nothing to elide (already a stub or small)."""
    if msg["role"] == "tool":
        content = msg.get("content") or ""
        if len(content) < min_chars or content.startswith("[elided"):
            return None
        first = content.strip().splitlines()[0][:160] if content.strip() else ""
        new = dict(msg)
        if first.startswith(SKILL_RESULT_PREFIX):
            skill = first[len(SKILL_RESULT_PREFIX) :].strip()
            new["content"] = (
                f"[elided by context compaction: instructions of skill '{skill}'. Call "
                f"load_skill('{skill}') again if you need them; its tools stay callable via skill_tool.]"
            )
        else:
            new["content"] = (
                f"[elided by context compaction: {len(content)} chars. First line: {first!r}. "
                "Re-run the command or re-read the file if you need it again.]"
            )
        return new
    if msg["role"] == "assistant" and msg.get("tool_calls"):
        new_calls, changed = [], False
        for call in msg["tool_calls"]:
            fn = call.get("function", {})
            key = _ELIDABLE_ARGS.get(fn.get("name", ""))
            if key:
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = None
                if isinstance(args, dict) and isinstance(args.get(key), str) and len(args[key]) >= min_chars:
                    args[key] = f"[elided {len(args[key])} chars; the file on disk has the content]"
                    call = copy.deepcopy(call)
                    call["function"]["arguments"] = json.dumps(args, ensure_ascii=False, sort_keys=True)
                    changed = True
            new_calls.append(call)
        if changed:
            new = dict(msg)
            new["tool_calls"] = new_calls
            return new
    return None


def elide_old_outputs(messages: list[Message], keep_recent_turns: int, min_chars: int) -> list[Message]:
    turns = split_turns(messages)
    cutoff = max(len(turns) - keep_recent_turns, 0)
    out = list(messages[:HEAD_LEN])
    for i, turn in enumerate(turns):
        for msg in turn:
            elided = _elide_message(msg, min_chars) if i < cutoff else None
            out.append(elided if elided is not None else msg)
    return out


def truncate_tool_outputs(messages: list[Message], max_chars: int) -> list[Message]:
    """Last resort when there is nothing older to drop: keep head+tail of every big tool output."""
    out = list(messages[:HEAD_LEN])
    half = max(max_chars // 2, 100)
    for msg in messages[HEAD_LEN:]:
        content = msg.get("content") or ""
        if msg["role"] == "tool" and len(content) > max_chars:
            msg = {
                **msg,
                "content": f"{content[:half]}\n[... {len(content) - 2 * half} chars truncated by context "
                f"compaction ...]\n{content[-half:]}",
            }
        out.append(msg)
    return out


# --------------------------------------------------------------------------- layer 2: summary


def deterministic_summary(dropped: list[Message]) -> str:
    """Fallback when the LLM summary is unavailable: a factual action log."""
    lines = ["## Actions taken (auto-generated log, LLM summary unavailable)"]
    for msg in dropped:
        if msg["role"] == "assistant":
            if msg.get("content"):
                lines.append(f"- note: {str(msg['content'])[:200]}")
            for call in msg.get("tool_calls") or []:
                fn = call.get("function", {})
                lines.append(f"- {fn.get('name')}({str(fn.get('arguments'))[:160]})")
        elif msg["role"] == "tool":
            first = (msg.get("content") or "").strip().splitlines()[:1]
            if first:
                lines.append(f"  -> {first[0][:160]}")
    return "\n".join(lines[-150:])


def build_compacted(
    messages: list[Message], task: str, recent: list[list[Message]], summary: str, pinned: str
) -> list[Message]:
    """`task` is the ORIGINAL user task, not messages[1] (which after a previous compaction already
    holds the old summary; reusing it would nest summaries and duplicate pinned skills)."""
    parts = [
        task,
        "\n\n[HARNESS] The earlier part of this session was compacted. Summary of the work so far:\n"
        f"<context_summary>\n{summary.strip()}\n</context_summary>",
    ]
    if pinned:
        parts.append(
            f"\n\nSkills you loaded earlier (still active):\n<loaded_skills>\n{pinned}\n</loaded_skills>"
        )
    parts.append("\n\nContinue the task from where you left off.")
    head: list[Message] = [messages[0], {"role": "user", "content": "".join(parts)}]
    flat_recent = _flatten(recent)
    # Never two user messages in a row: fold leading user messages of `recent` into the head.
    while flat_recent and flat_recent[0]["role"] == "user":
        head = append_user(head, str(flat_recent.pop(0)["content"]))
    return head + flat_recent


# --------------------------------------------------------------------------- orchestration


class Compactor:
    def __init__(
        self,
        config: CompactionConfig,
        tracker: TokenTracker,
        summarize: Callable[[list[Message]], str],
        pinned: Callable[[], str],
    ) -> None:
        self.cfg = config
        self.tracker = tracker
        self.summarize = summarize  # (messages_with_instruction) -> summary text; may raise
        self.pinned = pinned
        self.original_task: str | None = None  # captured before the first compaction rewrites messages[1]
        self._calls_since_summary = 10**9
        self._calls_since_compaction = 10**9
        self._tokens_after_last: int = 0

    def maybe_compact(
        self, messages: list[Message], force: bool = False
    ) -> tuple[list[Message], CompactionEvent | None]:
        """Called once before every LLM request. `force` = the server reported a context overflow."""
        if self.original_task is None:
            self.original_task = str(messages[1]["content"])
        self._calls_since_summary += 1
        self._calls_since_compaction += 1
        before = self.tracker.estimate(messages)
        usable = self.cfg.usable

        if force or before > usable * self.cfg.summarize_ratio:
            if force or self._calls_since_summary >= self.cfg.min_calls_between_summaries:
                return self._summarize(messages, before)
            # Just summarized: elide aggressively instead of re-summarizing the summary.
            return self._elide(messages, before, keep_recent=1, check_rate=False)

        if before > usable * self.cfg.elide_ratio:
            return self._elide(messages, before, keep_recent=self.cfg.keep_recent_turns, check_rate=True)
        return messages, None

    # ------------------------------------------------------------------ layer 1

    def _elide(
        self, messages: list[Message], before: int, keep_recent: int, check_rate: bool
    ) -> tuple[list[Message], CompactionEvent | None]:
        usable = self.cfg.usable
        if check_rate:
            grown = before - self._tokens_after_last >= usable * self.cfg.elide_min_growth_ratio
            cooled = self._calls_since_compaction >= self.cfg.elide_cooldown_calls
            if not (grown or cooled):
                return messages, None
        elided = elide_old_outputs(messages, keep_recent, self.cfg.elide_min_chars)
        gain = sum(self.tracker.count(m) for m in messages) - sum(self.tracker.count(m) for m in elided)
        # A tiny elision is not worth invalidating the cached prefix for.
        if gain < usable * self.cfg.elide_min_gain_ratio:
            return messages, None
        return self._done("elide", messages, elided, before)

    # ------------------------------------------------------------------ layer 2

    def _summarize(
        self, messages: list[Message], before: int
    ) -> tuple[list[Message], CompactionEvent | None]:
        self._calls_since_summary = 0
        turns = split_turns(messages)
        budget = int(self.cfg.usable * self.cfg.recent_budget_ratio)
        keep = min(self.cfg.keep_recent_turns, len(turns))
        while keep > 1 and self.tracker.count(_flatten(turns[-keep:])) > budget:
            keep -= 1
        recent, dropped = turns[len(turns) - keep :], turns[: len(turns) - keep]

        if not dropped:
            # Nothing old enough to summarize (e.g. one huge turn): shrink outputs instead.
            elided = elide_old_outputs(messages, 0, self.cfg.elide_min_chars)
            if elided != messages:
                return self._done("elide", messages, elided, before)
            truncated = truncate_tool_outputs(
                messages, max_chars=int(budget * self.tracker.chars_per_token / 2)
            )
            return self._done("truncate", messages, truncated, before)

        # Summarize on the *unmodified* conversation when it fits, so the request is a cache hit.
        source = messages
        if before + self.tracker.count(SUMMARY_INSTRUCTION) > self.cfg.usable:
            source = elide_old_outputs(messages, 0, self.cfg.elide_min_chars)
        kind, error = "summarize", None
        try:
            summary = self.summarize(append_user(source, SUMMARY_INSTRUCTION))
            if not summary.strip():
                raise ValueError("the model returned an empty summary")
        except Exception as e:  # any failure (HTTP, overflow, empty) -> deterministic fallback
            kind, error = "fallback", f"{type(e).__name__}: {e}"[:300]
            summary = deterministic_summary(_flatten(dropped))

        # Recent turns may still contain huge outputs; elide all but the last turn.
        recent_msgs = elide_old_outputs(
            [messages[0], messages[1], *_flatten(recent)], 1, self.cfg.elide_min_chars
        )
        task = self.original_task or str(messages[1]["content"])
        compacted = build_compacted(messages, task, split_turns(recent_msgs), summary, self.pinned())
        return self._done(kind, messages, compacted, before, error)

    def _done(
        self, kind: str, old: list[Message], new: list[Message], before: int, error: str | None = None
    ) -> tuple[list[Message], CompactionEvent | None]:
        if new == old:
            return old, None  # nothing changed: no event, cache prefix untouched
        self.tracker.reset()
        after = self.tracker.estimate(new)
        self._calls_since_compaction = 0
        self._tokens_after_last = after
        return new, CompactionEvent(kind, before, after, len(old), len(new), error)
