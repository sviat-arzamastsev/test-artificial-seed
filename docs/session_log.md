# Development session log

Log of the development session with the AI coding agent (Claude Code), newest last.

## 1. Project scaffold

- Created the structure: `AGENTS.md` (+ `CLAUDE.md` importing it), `baseline_agent.py` (original
  script + `.env` config + usage logging), `agent.py`, `tools.py`, `compaction.py`,
  `skill_manager.py`, 7 skills in `skills/`, `benchmark.py` with a broken fixture project,
  generated server log and hidden acceptance tests, README skeleton.
- Stack fixed to `requests` + `python-dotenv` for the harness; ruff + mypy (strict) + pytest for dev.
- Isolation: benchmark workdirs moved from `runs/` (inside the repo) to per-run `mkdtemp` dirs, so
  an agent cannot `ls ..` into the hidden acceptance tests or the other harness's solution.
- Validated the hidden acceptance suite: 1/18 on the broken fixture, 18/18 on a throwaway
  reference solution (kept outside the repo).
- Fake-LLM end-to-end run found a compaction bug: the second summarization reused `messages[1]`
  (task + old summary + pinned skills) as "the task", nesting summaries and duplicating skills,
  so a compaction could *grow* the context. Fixed by keeping the original task in `Compactor`.
  Tool output clipping now scales with the context window (≤ 8% of it).

## 2. Preparing the first live run (OpenAI gpt-4o-mini, simulated 10k window)

- Removed the `docker_deploy` skill (not needed for the benchmark task).
- Sized the harness for a 10k window: fixed head (system + tools + task) is ~2k tokens, so
  - reply reserve is capped at 15% of the window (the API still gets `max_tokens=4096`;
    the 10k limit is enforced by the harness, not by the server);
  - after summarization only skill names + tool schemas are pinned (pinning full skill texts,
    ~4.8k tokens for all skills, would immediately re-trigger compaction => infinite thrash);
    elided `load_skill` results get a stub telling the model to re-load the skill;
  - anti-thrash: no new LLM summary within 3 calls of the previous one (aggressive elision instead);
  - TokenTracker calibrates chars-per-token from real `usage.prompt_tokens` (the static 3.0 was
    ~2x pessimistic: real head = 737 tokens vs estimated 1.4k).
- Live smoke test of both harnesses against the API passed; launched the first full benchmark.

## 3. First live benchmark run (gpt-4o-mini, LLM_CONTEXT_WINDOW=10000) — runs/20261205_132746

- Bug: `--out` relative path was passed as AGENT_LOG_FILE to harnesses running in another cwd -> made absolute.
- Baseline: `cat server.log` (+17k tokens) and append-only history grew to 123k tokens, then HTTP 400
  (128k model limit) -> crash. 53 calls, 3.1M prompt tokens (96% served from OpenAI prompt cache), 1/18.
- Agent attempt 1 (kept as `agent_1.attempt1.*`): endless loop — clipped output spilled to a file,
  reading the spill file was clipped again into a new spill file, etc.; the loop guard keyed on
  (call, result) never fired because spill names differ; the model never loaded `log_debugging`.
  Fixes: read_file pages within the output budget (never spills), truncation hint asks to narrow
  the command, loop guard keyed on (call) only over the last 8 calls, system prompt asks to load
  relevant skills first, per-output budget 8% -> 12% of the window.
- Agent attempt 2: loaded log_debugging, used log_errors, fixed the `writer` column, wrote migrations,
  stayed within 2.4k-6.5k tokens for 215 calls (52 compactions), 1.03M prompt tokens (78% cached),
  but gpt-4o-mini broke indentation of app/main.py with repeated `edit_file(replace_all)` and ignored
  up to 7 loop-guard nudges -> max_turns, 0/18.
- Bug: acceptance total parsed as 0 because repo-level `addopts=-q` + `-q` = `-qq` -> fixed (`-o addopts=`),
  added `--report --reevaluate`.
- Open issues for the next iteration: escalate ignored loop-guard nudges to a hard block; skip elisions
  whose gain is tiny (each one breaks the cache prefix); syntax-check .py files after write/edit
  (deterministic feedback); try a stronger model.

## 4. Second iteration: hardening, generic skills, tests (gpt-6.1-terra, LLM_CONTEXT_WINDOW=40000)

Review feedback from the user after run 1, and what was done:

- **Loop guard only warned.** `LoopGuard` now *blocks* (does not execute) a repeated successful
  mutation (`write_file`/`edit_file` with identical args — the snowballing `replace_all` indentation
  edit from run 1) and a third identical call whose last two results were equal; repeated blocked
  calls escalate to "stop, re-read, re-plan". Calls whose results change (e.g. `pytest` between
  edits) are never blocked. Keys use canonical JSON; results ignore volatile parts.
- **Edits.** `edit_file` rejects empty `old_string` and `old == new` (no idle steps); "not found"
  now shows the closest region (or says it differs only in whitespace) — this was 61 of 71 edit
  errors in run 1; an edit that would make a valid `.py`/`.json` invalid is rejected atomically;
  a note warns when `new_string` contains `old_string`. `write_file` rejects identical content and
  reports syntax errors after writing.
- **Elision broke the cache for tiny gains.** Elision now needs a minimum gain (8% of the window)
  and a cooldown (context growth ≥ 10% or ≥ 6 calls since the last compaction); a compaction that
  changes nothing produces no event.
- **Two consecutive user messages.** The summarizer instruction is merged into a trailing user
  message (`append_user`); `build_compacted` folds any number of leading user turns;
  `validate_messages` checks all protocol invariants (used throughout the tests).
- **`dropped == []` and swallowed errors.** With nothing old enough to summarize, the last turn is
  elided or truncated (`truncate` event); an overflow with nothing left to compact now fails loudly;
  a failed summary records its error in the event (`fallback`, shown in logs).
- **Two token estimators.** `estimate_tokens()` removed from compaction logic; `TokenTracker.count()`
  (calibrated) is the single source.
- **Skills not loaded** (usage log of run 1: only `log_debugging`, 3×, never fastapi/sqlite/pytest/git).
  Added `triggers` to every skill, deterministic suggestions in the first user message, auto-loading
  of a skill when its tool is called, lenient JSON-string arguments, and `detail` (skill/tool name)
  in the usage log + "skills loaded" column in the report.
- **Skills too tailored to the task.** Rewrote all skills generically (no books/reviews, no
  "this error means that planted bug"); `log_errors` now handles Python/Java/JS traces, groups other
  ERROR lines by normalized message and HTTP 4xx/5xx by endpoint (query param names kept), hides
  library frames; new generic `code_navigation` skill (`repo_map`, `find_symbol`). Found and fixed a
  benchmark artifact on the way: the log generator cut the last traceback at line 500.
- **New model / API.** `gpt-6.1-terra` rejects `max_tokens` (needs `max_completion_tokens`), any
  non-default `temperature`, and function tools with reasoning in `/v1/chat/completions`. Added
  `LLM_TOKEN_PARAM`, optional `LLM_TEMPERATURE`, `LLM_EXTRA_BODY` (both harnesses, config only for the
  baseline) and automatic adaptation to 400 `unsupported_parameter/value` in `agent.py`.
- **Window 40k**: `recent_budget_ratio` 0.25 → 0.30, `keep_recent_turns` 6 → 8.
- **Tests**: 83 unit tests (`tests/`), fake LLM, no network: cache-prefix invariants, protocol,
  compaction edge cases, loop guard, edit checks, skills, API adaptation/retries/overflow, benchmark
  parsing. Also fixed on the way: dataclass-in-dynamically-imported-module bug (`sys.modules`).
- **Run 2** (runs/20261205_141738 → docs/benchmark/run2_gpt-6.1-terra_40k): both 18/18. Agent: 17
  calls, peak context 18.3k vs 25.8k, total prompt 213k vs 146k but uncached 25.7k vs 26.7k (cache
  hit 88% vs 82%), 1 elision, 0 tool errors, 6 skills loaded. Overhead identified: broad skill
  suggestions (6 of 7) keep ~3–4k tokens of skill bodies in every call.
- README filled (results, charts, Q&A); `scripts/export_session.py` exports the redacted Claude Code
  transcript to `docs/agent_session_transcript.md`.
