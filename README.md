# artificial_seed — a coding-agent harness with dynamic skills and cache-friendly compaction

A minimal OpenAI-compatible coding agent and its improved version:

- [`baseline_agent.py`](baseline_agent.py) — the original single-file loop with one `bash` tool
  (kept frozen for the comparison; only `.env` config, API-compatibility options and usage logging added);
- [`agent.py`](agent.py) — the new harness with
  - **dynamic skill/tool loading**: the system prompt holds a one-line index per skill; instructions
    and extra tools are pulled in on demand, without ever changing the system prompt or `tools`;
  - **smart context compaction**: ingestion clipping → rate-limited elision → LLM summarization,
    designed so the KV-cache prefix survives as long as possible;
  - a hardened tool loop: parallel tool calls, schema validation, deterministic edit checks,
    loop blocking, API-parameter adaptation, retries, safety policy.

Everything was developed with an AI coding agent (Claude Code): rules in [`AGENTS.md`](AGENTS.md)
(imported by [`CLAUDE.md`](CLAUDE.md)), curated log in [`docs/session_log.md`](docs/session_log.md),
full redacted transcript in [`docs/agent_session_transcript.md`](docs/agent_session_transcript.md).

## Contents

- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Benchmark](#benchmark)
- [Results](#results)
- [Q&A](#qa)
- [Limitations and next steps](#limitations-and-next-steps)

## Architecture

| Module | Responsibility |
|---|---|
| [`agent.py`](agent.py) | Config, OpenAI-compatible client (retries, overflow detection, parameter adaptation), `LoopGuard`, agent loop, tool dispatch, usage log |
| [`tools.py`](tools.py) | Core tools `bash`, `read_file`, `write_file`, `edit_file`; `ToolSpec`; tiny JSON-schema validator; output clipping; syntax checks |
| [`compaction.py`](compaction.py) | `TokenTracker` (single token source), elision, summarization, protocol validation (`validate_messages`, `append_user`) |
| [`skill_manager.py`](skill_manager.py) | Skill discovery, index, trigger-based suggestions, `load_skill` / `skill_tool` meta-tools, auto-loading |
| [`skills/`](skills) | `code_navigation`, `code_quality`, `fastapi_dev`, `git_workflow`, `log_debugging`, `pytest_testing`, `sqlite_migrations` |
| [`benchmark.py`](benchmark.py) | Before/after benchmark: isolated run dirs, generated log, hidden acceptance tests, tables, charts |
| [`tests/`](tests) | 83 unit tests, no network (scripted fake LLM) |

### Request layout (what the server sees)

```
tools      = [bash, read_file, write_file, edit_file, load_skill, skill_tool]   ← static for the session
system     = rules + skill index (name: description, sorted)                     ← static for the session
messages   = [user: task + "[HARNESS] Skills matching this task: …"]             ← fixed from turn 1
             [assistant(tool_calls…), tool, tool, …]                             ← append-only
             …                                                                   ← rewritten only by a compaction event
```

### Dynamic skills

- A skill is `skills/<name>/SKILL.md` (frontmatter `name`, `description`, `triggers`) plus an optional
  `tools.py` exporting `TOOLS: list[ToolSpec]`. Skills are generic (log triage for Python/Java/JS
  logs, migrations, testing, …), not tuned to the benchmark.
- The system prompt contains only the index (~240 tokens for 7 skills instead of ~3.3k for all
  bodies + tool schemas; the gap grows linearly with the number of skills).
- `load_skill(name)` returns the body + the skill's tool schemas **as a tool result** — appended at the
  end of the conversation, so the cached prefix is untouched.
- Skill tools are called through the stable meta-tool `skill_tool(name, arguments)`; the `tools`
  array never changes. Direct calls by name and JSON-string arguments are accepted leniently.
- Models skip optional steps, so two deterministic aids: `triggers` keywords are matched against the
  task and the matching skills are suggested *in the first user message* (cache-safe), and calling a
  tool of a not-yet-loaded skill auto-loads it instead of failing.
- After summarization only skill names + tool schemas are pinned; elided skill bodies get a stub
  "call `load_skill` again", and re-loading returns the full text.

### Compaction

| Layer | Trigger | Cost | Cache effect |
|---|---|---|---|
| 0. Ingestion | every tool result | none | none — happens *before* append; `bash` keeps head+tail and spills the rest to a file, `read_file` pages within a budget |
| 1. Elision | > 55% of the usable window, only if it frees ≥ 8% of the window AND (context grew ≥ 10% or ≥ 6 calls since the last compaction) | none | one miss from the first newly elided message; stubs are stable, so the next elision keeps the earlier prefix |
| 2. Summary | > 75% (or a server overflow error), ≥ 3 calls since the last summary | 1 LLM call (same prefix + instruction ⇒ cache hit) | one miss after the head; the new prefix `[system, task+summary+pinned skills, recent turns]` is stable again |

Edge cases are explicit: nothing old enough to summarize ⇒ elide/truncate the last turn's outputs;
nothing to change ⇒ no event (and an overflow then fails loudly instead of looping); a failed summary
⇒ deterministic action-log fallback with the error recorded in the event. Compaction cuts only at
turn boundaries and never produces two consecutive `user` messages (`validate_messages` checks it in
tests). All token numbers come from `TokenTracker`, anchored on real `usage.prompt_tokens` with a
calibrated chars-per-token ratio.

## Quick start

```bash
uv sync                          # runtime + dev + bench dependency groups
cp .env.example .env             # LLM_BASE_URL / LLM_API_KEY / LLM_MODEL, see comments inside
uv run python agent.py "list the files here and summarize the project"
uv run python benchmark.py       # baseline first, then agent; results in runs/<stamp>/
uv run python benchmark.py --report runs/<stamp> --reevaluate   # rebuild tables without API calls
uv run ruff check . && uv run mypy . && uv run pytest            # checks
```

`.env` options: `LLM_CONTEXT_WINDOW` (may be set below the real window to force compaction),
`LLM_MAX_TOKENS`, and API compatibility for newer OpenAI models — `LLM_TOKEN_PARAM=max_completion_tokens`,
empty `LLM_TEMPERATURE`, `LLM_EXTRA_BODY={"reasoning_effort": "none"}` (gpt-6.x supports function
tools in `/v1/chat/completions` only without reasoning). `agent.py` also adapts automatically to a
400 `unsupported_parameter`; the baseline does not.

## Benchmark

**Task** ([`bench/task.md`](bench/task.md), identical for both harnesses): a broken FastAPI + SQLite
service ([`bench/fixture`](bench/fixture), 3 files) and a generated, seeded 500-line noisy
`server.log` with 22 stack traces. The agent must find root causes from the log (missing 404 check,
wrong column, missing commit, route shadowing, SQL injection), fix them, replace the ad-hoc schema with
versioned SQL migrations, add 4 endpoints, write ≥ 12 tests and commit to git.

**Method** ([`benchmark.py`](benchmark.py)):
1. each run gets an isolated temp dir outside the repo (the agent can't `ls ..` into the hidden tests
   or the other harness's solution);
2. the harness runs with `AGENT_LOG_FILE`; every LLM call logs prompt/completion/cached tokens;
3. afterwards the agent's own tests and the **hidden acceptance suite** ([`bench/acceptance`](bench/acceptance),
   18 tests, copied in only after the run) are executed; success = 18/18. The suite was validated:
   1/18 on the broken fixture, 18/18 on a reference solution;
4. usage logs are parsed into tables and charts.

## Results

### Run 2 — current harness, `gpt-6.1-terra`, window 40k ([details](docs/benchmark/run2_gpt-6.1-terra_40k/results.md))

| | baseline | agent |
|---|---|---|
| Acceptance (hidden tests) | ✅ **18/18** | ✅ **18/18** |
| Agent's own tests | 20 passed | 24 passed |
| LLM calls | 8 | 17 |
| Prompt tokens, total | 146,494 | 212,574 |
| — of them cached | 119,746 (82%) | 186,851 (88%) |
| — **uncached** | **26,748** | **25,723** |
| Completion tokens | 8,151 | 5,925 |
| Peak context | 25,793 | **18,337** (−29%) |
| Compactions | 0 | 1 (elide 18.7k → 10.4k) |
| Tool errors / blocked calls | n/a | 0 / 39, 0 blocked |
| Skills loaded | n/a | 6 (all suggested) |
| Wall time | 109 s | 103 s |

![run 2 context per call](docs/benchmark/run2_gpt-6.1-terra_40k/context_per_call.png)

### Run 1 — first harness version, `gpt-4o-mini`, window 10k ([details](docs/benchmark/run1_gpt-4o-mini_10k/results.md))

| | baseline | agent (v1 harness) |
|---|---|---|
| Acceptance | ❌ 1/18 — crashed: HTTP 400, context 123k > 128k limit | ❌ 0/18 — max turns |
| LLM calls | 53 | 215 |
| Prompt tokens, total | 3,106,410 | **1,031,359** (−67%) |
| — cached | 2,989,312 (96%) | 801,152 (78%) |
| Peak context | 123,565 | **6,455** |
| Compactions | 0 | 52 |

![run 1 context per call](docs/benchmark/run1_gpt-4o-mini_10k/context_per_call.png)

### What the numbers say

- **Context is bounded.** The baseline grows linearly and dies on a long task with a weak model
  (run 1: `cat server.log` adds 17k tokens, then 53 turns of history → 128k overflow). The agent
  never exceeded its 10k/40k budget; in run 2 its peak is 29% lower with a 40k budget that the task
  never really stressed.
- **Total vs. uncached tokens.** With a strong model the task takes only 8–17 calls, so the
  baseline's cost is dominated by one 17k log dump re-sent 7 times. The agent made more, smaller
  calls (6 parallel skill loads + targeted reads), so its *total* prompt tokens are 45% higher,
  but almost all of it is cache hits: **uncached tokens are equal (25.7k vs 26.7k)**. Cache hit
  rate went *up* (82% → 88%) despite the compaction — the stable-prefix design works: from call 2
  on, the whole system+tools prefix is always cached, and the single elision caused exactly one miss.
- **Skills work as tools, not just text.** `log_errors` turned the 40 KB / ~12k-token log into a
  1.8 KB report (2 trace groups + HTTP 4xx/5xx by endpoint, including the 422s that reveal the route
  shadowing bug); in run 1 (before trigger suggestions) the model loaded only 1 of 5 relevant skills,
  in run 2 it loaded all suggested ones.
- **Robustness issues found by the weak model** were fixed and covered by tests: spill-file read
  loops, ignored loop warnings (now a hard block), indentation-breaking repeated `replace_all`
  edits (now blocked + atomic syntax check), 61 "old_string not found" errors (now with the closest
  matching region).
- **Observed overhead / next optimization:** trigger matching suggested 6 skills (incl.
  `code_navigation`, whose triggers are broad); ~3–4k tokens of skill bodies then ride along in every
  call. Ranking suggestions and capping them, or shorter skill bodies, would cut the agent's total.
- Single run per configuration — enough to show the mechanisms, not to estimate variance
  (`benchmark.py --runs N` exists).

## Q&A

### How to do compaction and skill loading without invalidating the prompt cache (KV-cache prefix) on every step?

LLM servers can reuse the prompt cache only when the start of the request (`tools`, `system`, and the beginning of `messages`) stays exactly the same as in the previous call. If you edit or remove anything in the middle, everything after that point misses the cache.

To avoid breaking the cache on every step, the harness follows four simple rules:

1. **Keep `tools` and `system` fixed for the whole session.**  
   `agent.py` builds `system_prompt` and `tool_schemas` once when the agent starts and never edits them later. The system prompt only has a sorted `name: description` list of skills (`SkillManager.index_text()`), and `tools` always stays the same: the 4 core tools plus `load_skill` and `skill_tool`.

2. **Load skills by appending to the end of `messages`.**  
   When the model calls `load_skill(name)`, the skill instructions and its tool descriptions are returned as a regular `tool` message at the end of the conversation. Extra skill tools are always called through `skill_tool(name, arguments)`, so we never add new tool schemas to `tools`. Task-based skill hints (`SkillManager.suggest()`) are added only once into the first `user` message (`Agent.initial_messages()`).

3. **Keep history append-only between compactions.**  
   Large command outputs are clipped before they enter `messages` (`ToolContext.clip()`), and `read_file` pages files within a character budget instead of dumping everything. Tool-call `arguments` produced by the model are also kept as-is without reformatting.

4. **Compact rarely, in batches, and reuse the cache when summarizing.**  
   - *Layer 1 (elision):* `compaction.py` replaces old tool outputs and large `write_file`/`edit_file` arguments (older than the last 8 turns) with short fixed stubs. To avoid breaking the cache every turn, elision runs only above 55% of the usable window, only if it saves at least 8% of the window, and only after 10% context growth or 6 calls since the last compaction. Because stubs don't change once written, the next elision keeps everything before the newly elided turn cached.
   - *Layer 2 (summarization):* Above 75% of the window (or on a context-overflow error, at least 3 calls after the previous summary), `Agent._summarize()` sends the same `system`, `tools`, and `messages` with one summary instruction added at the end, so the summary call itself hits the cache. Afterward, `messages` becomes `[system, original task + summary + compact skill names/tool schemas, recent turns]`, which starts a new stable prefix. We pin only skill names and tool schemas instead of full skill texts so the compacted context stays small.

In Run 2, this gave an **88% cache hit rate** for `agent.py` (vs 82% for `baseline_agent.py`): from call 2 onward, every call reused the cached prefix, and the single elision before the final turn caused only one partial miss while keeping the `system + tools + first user` prefix cached.

### Which tool errors should be returned to the model for self-correction, and which should the harness intercept deterministically?

Simple rule: **if fixing the problem requires understanding the task or the code, return it to the model with helpful context; if the problem is mechanical or outside the model's control, handle it in the harness.**

**Handled by the harness (without spending model turns or failing the run):**
- **API and network issues** (`agent.py`): connection errors, timeouts, and HTTP 408/409/429/5xx are retried with backoff and `Retry-After`. Unsupported API parameters (`max_tokens`, `temperature` on HTTP 400) are adapted automatically by `LLMClient._adapt()`.
- **Context overflow** (`agent.py`): HTTP 400/413 overflow errors trigger forced compaction and retry in `Agent._call_llm()` — the model never sees the error.
- **Oversized outputs, hangs, and unsafe commands** (`tools.py`): `ToolContext.clip()` keeps the start and end of huge outputs and saves the full text to a temp file; `_read_file()` pages large files; `run_command()` disables interactive prompts (`stdin=DEVNULL`, `PAGER=cat`) and kills the whole process group on timeout; `_BLOCKED_PATTERNS` blocks commands like `rm -rf /` or `git push --force`.
- **Small tool-call format mistakes** (`skill_manager.py`, `agent.py`): calling a skill tool directly (instead of via `skill_tool`) is routed automatically; calling a tool from an unloaded skill auto-loads that skill; JSON-string `arguments` in `skill_tool` are parsed; empty or cut-off replies (`finish_reason == "length"`) get a short prompt to continue.
- **Pointless or file-breaking edits and loops** (`tools.py`, `agent.py`): empty or no-op `edit_file` calls and identical `write_file` calls are rejected before touching disk; `edit_file` rejects changes that would break syntax in a valid `.py` or `.json` file without modifying the file; `LoopGuard` stops running repeated identical mutations or calls that return the same result twice.

**Returned to the model as tool output / `Error: ...` for self-correction:**
- **Command and test failures** (`tools.py`): non-zero exit codes, tracebacks, and failing `pytest` runs go back to the model so it can read the error and fix the code.
- **Syntax errors in `write_file`** (`tools.py`): the file is saved (so the model doesn't have to resend the whole file), and an `Error:` with the line number and code snippet tells it what to fix with `edit_file`.
- **`edit_file` search problems** (`tools.py`): when `old_string` is not found, `_closest_region()` shows the closest lines in the file (and notes if only whitespace differs); when it matches multiple places, the error asks for more context or `replace_all=true`.
- **Invalid calls** (`agent.py`, `tools.py`, `skill_manager.py`): broken JSON arguments, unknown tool or skill names, schema mismatches (`validate_args()`), missing files, or reading past the end of a file.
- **Repeated-call blocks** (`agent.py`): when `LoopGuard` blocks a call, it returns an `Error:` explaining why and tells the model to re-read the file or change its plan.

## Limitations and next steps

- One run per configuration; run `benchmark.py --runs 3` for variance.
- Run 1 used the first harness version; the current harness wasn't re-run on `gpt-4o-mini`.
- Skill suggestions are keyword-based and broad (6/7 skills for this task); rank + cap them.
- A 40k budget was not a real constraint for a strong model on this task; a longer multi-task
  scenario would stress compaction more.
- Token estimates between server anchors are char-based (no tokenizer dependency by design).

## Repository

```
agent.py  tools.py  compaction.py  skill_manager.py     # the new harness
baseline_agent.py                                       # the original (frozen)
skills/<name>/SKILL.md [+ tools.py]                     # 7 generic skills
benchmark.py  bench/{fixture,acceptance,task.md}        # benchmark
tests/                                                  # 83 unit tests (fake LLM, no network)
docs/benchmark/                                         # results, charts, usage logs, transcripts of both runs
docs/session_log.md  docs/agent_session_transcript.md   # development log with the AI agent
scripts/export_session.py                               # transcript exporter (redacts e-mails/keys/home dir)
AGENTS.md  CLAUDE.md                                    # rules for AI agents
```
