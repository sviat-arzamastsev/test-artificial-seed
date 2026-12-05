# AGENTS.md — rules for AI agents working on this repository

This repo is a **minimal coding-agent harness** (an LLM loop with tools) and a benchmark that
compares it to the original single-file baseline. Read this file fully before changing code.

## Goal of the project

1. `agent.py` — improved harness with:
   - **dynamic skill/tool loading** (`skill_manager.py`, `skills/`): only a compact skill index
     lives in the system prompt; full instructions and extra tools are loaded on demand;
   - **smart context compaction** (`compaction.py`) when the context window fills up.
2. `baseline_agent.py` — the original script, kept for comparison. Only allowed changes:
   config from `.env` and per-call token-usage logging. Do **not** improve its logic.
3. `benchmark.py` — runs the same long multi-step task with both harnesses in isolated
   directories, measures tokens / success, and produces comparison tables and charts.
4. `README.md` — results (tables, charts) and design answers.

## Language

Everything in the repo is in **English**: code, comments, docstrings, commit messages, Markdown.

## Stack (do not expand scope)

- Python **3.10+** (code must run on 3.10: no `type X = ...`, no `except*` needed, etc.).
- Runtime dependencies: `requests`, `python-dotenv`. **Nothing else** in the harness.
  - No LLM SDKs (`openai`, `anthropic`, `litellm`), no agent frameworks (`langchain`, ...),
    no `tiktoken`, no `jsonschema`, no `pyyaml`. Write small helpers instead.
- Dev: `pytest`, `ruff`, `mypy` (strict), `types-requests`.
- Benchmark-only (`bench` group): `fastapi`, `httpx`, `matplotlib`. The harness itself must
  never import them.
- The LLM API is any **OpenAI-compatible** `/v1/chat/completions` endpoint, called with
  plain `requests`.
- Package manager: `uv` (`uv sync`, `uv run ...`).

Adding a new dependency requires an explicit reason in the PR/commit message.

## Repository layout

```
agent.py            # harness: config, LLM client, agent loop, tool dispatch
tools.py            # core tools (bash, read_file, write_file, edit_file), ToolSpec, arg validation
compaction.py       # token accounting + compaction strategies
skill_manager.py    # skill discovery, index for the system prompt, load_skill / skill_tool
skills/<name>/      # SKILL.md (frontmatter: name, description, triggers, activate_*) + optional tools.py
baseline_agent.py   # original harness (frozen)
benchmark.py        # before/after benchmark runner
bench/fixture/      # intentionally BROKEN pet project copied into each run dir (do not "fix")
bench/acceptance/   # hidden acceptance tests, copied in only after the agent finished
bench/task.md       # the benchmark prompt (identical for both harnesses)
tests/              # unit tests for the harness
docs/               # session logs, extra notes
runs/               # benchmark outputs (gitignored)
```

## Architecture rules (hard requirements)

### Prompt-cache (KV-cache prefix) friendliness
The serving engine reuses the KV cache only for an **identical token prefix**. Therefore:

- The **system prompt is static** for a session: no timestamps, no counters, no dynamic
  state. The skill index in it is sorted deterministically.
- The **`tools` list is static** for a session (same order, same JSON). Never add or remove
  tool schemas mid-session. Dynamically loaded skill tools are described in a *tool result*
  and invoked through the stable `skill_tool` meta-tool.
- `messages` is **append-only**. Never edit, reorder or delete earlier messages, except inside
  an explicit compaction event in `compaction.py` (which is rare, batched, and logged).
- Loading a skill **appends** its content at the end of the conversation (as the result of
  the `load_skill` call); it never touches the system prompt.
- Keep tool-call `arguments` strings exactly as the model produced them.
- Serialization is deterministic (`json.dumps(..., ensure_ascii=False, sort_keys=True)` for
  anything the harness generates).
- The compaction summarizer request reuses the same system prompt + tools + message prefix
  and only appends an instruction at the end, so it hits the cache too.
- Every history rewrite (elision/summary) invalidates the cache from the first changed message:
  compaction must be rare and worth it (minimum gain, cooldown by calls or growth, anti-thrash
  between summaries). A compaction that changes nothing must not produce an event.
- Harness hints that depend only on the task (e.g. suggested skills) go into the FIRST user
  message, never into the system prompt or later rewrites.

### Message protocol
- **Parallel tool calls**: one `assistant` message containing *all* `tool_calls`, followed by
  one `tool` message per call, in the same order, each with the matching `tool_call_id`.
- Never leave an `assistant` message with `tool_calls` without all its `tool` results
  (compaction must cut only at turn boundaries).
- Never two consecutive `user` messages (some chat templates reject them): merge instead
  (`compaction.append_user`). `compaction.validate_messages` checks all protocol invariants.
- Token numbers come from ONE source: `compaction.TokenTracker` (anchored on real
  `usage.prompt_tokens`, chars-per-token calibrated). Don't add parallel estimators.

### Errors
- Errors the model can fix (non-zero exit, bad arguments, file not found, `edit_file`
  mismatch, unknown tool, invalid JSON args, test failures) are returned as tool results
  with an actionable message.
- Infrastructure errors (HTTP 429/5xx, connection errors, context overflow, unsupported API
  parameters, timeouts of the LLM call, oversized outputs, blocked dangerous commands) are
  handled **deterministically by the harness** (retry/backoff, compaction, parameter adaptation,
  truncation/paging, policy).
- Edits are validated deterministically: no-op/empty edits are rejected; an edit that would make
  a valid `.py`/`.json` file invalid is rejected atomically; not-found edits return the closest
  matching region.
- `LoopGuard` blocks (does not execute) a repeated successful mutation and a third identical
  call with an unchanged result; ignored blocks escalate to a "stop and re-plan" message.
- Tool functions never raise into the loop: they raise `ToolError`, which the dispatcher
  turns into a tool result.

### Observability
- Every LLM call appends one JSON line to the usage log (`AGENT_LOG_FILE`): prompt,
  completion and cached tokens, message count, event type. Both harnesses use the same
  format so `benchmark.py` can parse them.

## Code style

- `ruff check .` and `ruff format --check .` must pass; `mypy .` (strict) must pass.
- Type hints everywhere; prefer `dataclass`es and small pure functions.
- No global mutable state except module-level constants. Config comes from `.env` via
  `python-dotenv` and is passed explicitly.
- Comments explain *why*, not *what*. Keep modules focused (one responsibility each).
- Never commit `.env` or anything from `runs/`.

## Testing

- Unit tests in `tests/` with `pytest`; no network: the LLM is replaced by a fake client.
- Every module (`tools`, `compaction`, `skill_manager`, `agent`) gets its own test file.
  Required coverage: cache-prefix invariants (system prompt/tools are byte-identical across
  turns, messages are append-only between compactions), tool-call/result pairing after
  compaction, skill loading, argument validation, error routing.
- Run before every commit: `uv run ruff check . && uv run mypy . && uv run pytest`.

## Skills

- One directory per skill in `skills/`, name in `snake_case`.
- `SKILL.md` starts with frontmatter (`name`, `description` — one line, used in the index;
  `triggers` — comma-separated keywords used to rank task-level suggestions (max 2);
  optional `activate_cmd` / `activate_path` / `activate_text` — regexes that trigger a one-time
  just-in-time hint when a tool call enters the skill's area), then concise, actionable
  instructions (commands, checklists, pitfalls). Keep it < 150 lines.
- Skills are loaded step by step, not all up front. `load_skill` never re-sends a body that is
  still in the context; after compaction elides it, the full text is returned again.
- Skills must be **general** (useful for any project in their area), never tuned to the benchmark
  task: no benchmark-specific names, bugs or solutions.
- Optional `tools.py` exports `TOOLS: list[ToolSpec]`. Skill tools must be deterministic,
  bounded in output size and raise `ToolError` on failure.

## Workflow for agents

1. Read the relevant module and its tests before editing.
2. Make the smallest change that solves the task; don't refactor unrelated code.
3. Run lint, types and tests; fix everything you broke.
4. Commit with a conventional message (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`).
5. Append a short entry to `docs/session_log.md` describing what was done and why.
