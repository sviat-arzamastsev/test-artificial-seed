"""Before/after benchmark: baseline_agent.py vs agent.py on the same long multi-step task.

For every run and harness:
  1. create an isolated temp dir (/tmp/bench_<harness>_<i>_*/bookshelf) with a copy of bench/fixture (a broken FastAPI service)
     and a generated, seeded ~500-line server.log containing stack traces;
  2. run the harness with bench/task.md as the prompt (AGENT_LOG_FILE -> usage.jsonl);
  3. evaluate: the agent's own tests (`pytest tests`) and the hidden acceptance tests
     (bench/acceptance, copied in only after the agent finished);
  4. parse usage.jsonl into metrics.
Usage logs, transcripts, results.json, results.md (tables) and charts (PNG) go to runs/<stamp>/.

Usage:
  uv run python benchmark.py                       # 1 run of each harness, baseline first
  uv run python benchmark.py --runs 3 --timeout 3600
  uv run python benchmark.py --harness agent       # only the new harness
  uv run python benchmark.py --report runs/<stamp> # rebuild tables/charts from an existing run
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "bench" / "fixture"
ACCEPTANCE = ROOT / "bench" / "acceptance"
TASK = ROOT / "bench" / "task.md"
HARNESSES = {"baseline": ROOT / "baseline_agent.py", "agent": ROOT / "agent.py"}
COLORS = {"baseline": "#257de0", "agent": "#f47230"}  # categorical slots 1-2 of the reference palette


# --------------------------------------------------------------------------- fixture + log


def _line_of(path: Path, needle: str) -> int:
    for i, line in enumerate(path.read_text().splitlines(), 1):
        if needle in line:
            return i
    raise ValueError(f"{needle!r} not in {path}")


def _traceback(app_dir: Path, frames: list[tuple[str, str, str]], exc: str) -> list[str]:
    """Uvicorn-style traceback; project frames point at the real fixture line numbers."""
    site = "/usr/local/lib/python3.10/site-packages"
    lines = [
        "Traceback (most recent call last):",
        f'  File "{site}/uvicorn/protocols/http/h11_impl.py", line 404, in run_asgi',
        "    result = await app(  # type: ignore[func-returns-value]",
        f'  File "{site}/fastapi/applications.py", line 1054, in __call__',
        "    await super().__call__(scope, receive, send)",
        f'  File "{site}/starlette/routing.py", line 72, in app',
        "    response = await func(request)",
        f'  File "{site}/fastapi/routing.py", line 278, in app',
        "    raw_response = await run_endpoint_function(",
        f'  File "{site}/starlette/concurrency.py", line 42, in run_in_threadpool',
        "    return await anyio.to_thread.run_sync(func, *args)",
    ]
    for file, func, code in frames:
        lineno = _line_of(app_dir / file, code)
        lines += [f'  File "/srv/bookshelf/app/{file}", line {lineno}, in {func}', f"    {code}"]
    return [*lines, exc]


def generate_server_log(
    app_dir: Path, seed: int = 1234, n_lines: int = 500, extra_noise: bool = False
) -> str:
    """A noisy production log: access lines, debug chatter and a few recurring stack traces.

    `extra_noise` interleaves realistic distractors from an independent RNG (so the base sequence,
    and therefore the 500-line log of runs 1-2, stays reproducible): slow-query warnings, worker
    chatter and a recurring *external* error (metrics push failing, library frames only) that is
    not a bug in the project.
    """
    rng = random.Random(seed)
    noise_rng = random.Random(seed + 1)
    t = datetime(2026, 11, 28, 9, 0, 0)
    out: list[str] = []
    missing_book = _traceback(
        app_dir,
        [
            ("main.py", "get_book", "return db.row_to_book(row)"),
            ("db.py", "row_to_book", "return Book(id=row[0], title=row[1], author=row[2], year=row[3])"),
        ],
        "TypeError: 'NoneType' object is not subscriptable",
    )
    bad_column = _traceback(
        app_dir,
        [
            (
                "main.py",
                "list_books",
                'rows = conn.execute("SELECT * FROM books WHERE writer = ?", (author,)).fetchall()',
            )
        ],
        "sqlite3.OperationalError: no such column: writer",
    )
    external = [
        "Traceback (most recent call last):",
        '  File "/usr/local/lib/python3.10/site-packages/prometheus_client/exposition.py", line 314, in push_to_gateway',
        "    _use_gateway('PUT', gateway, job, registry, grouping_key, timeout, handler)",
        '  File "/usr/local/lib/python3.10/site-packages/urllib3/connection.py", line 203, in _new_conn',
        "    sock = connection.create_connection(",
        "ConnectionRefusedError: [Errno 111] Connection refused",
    ]
    next_id = 41

    def stamp(level: str, logger: str) -> str:
        nonlocal t
        t += timedelta(milliseconds=rng.randint(40, 4000))
        return f"{t:%Y-%m-%d %H:%M:%S},{t.microsecond // 1000:03d} {level:<8} [{logger}]"

    def access(method: str, path: str, status: int) -> str:
        ip = f"10.0.{rng.randint(0, 9)}.{rng.randint(2, 250)}"
        rid = f"{rng.getrandbits(64):016x}"
        ms = rng.randint(2, 180)
        return f'{stamp("INFO", "uvicorn.access")} {ip}:{rng.randint(30000, 65000)} - "{method} {path} HTTP/1.1" {status} ({ms}ms) req_id={rid}'

    while True:
        before = len(out)
        roll = rng.random()
        if roll < 0.30:
            out.append(access("GET", "/books", 200))
        elif roll < 0.42:
            out.append(access("GET", f"/books/{rng.randint(1, 40)}", 200))
        elif roll < 0.50:
            # POST "succeeds" but the row is never committed -> the follow-up GET 500s.
            out.append(f"{stamp('DEBUG', 'app.db')} INSERT INTO books ... lastrowid={next_id}")
            out.append(access("POST", "/books", 200))
            if rng.random() < 0.6:
                out.append(access("GET", f"/books/{next_id}", 500))
                out.append(f"{stamp('ERROR', 'uvicorn.error')} Exception in ASGI application")
                out.extend(missing_book)
            next_id += 1
        elif roll < 0.56:
            out.append(access("GET", f"/books/{rng.randint(500, 9999)}", 500))
            out.append(f"{stamp('ERROR', 'uvicorn.error')} Exception in ASGI application")
            out.extend(missing_book)
        elif roll < 0.62:
            author = rng.choice(["Frank%20Herbert", "Jane%20Austen", "Ursula%20K.%20Le%20Guin"])
            out.append(access("GET", f"/books?author={author}", 500))
            out.append(f"{stamp('ERROR', 'uvicorn.error')} Exception in ASGI application")
            out.extend(bad_column)
        elif roll < 0.68:
            q = rng.choice(["python", "dune", "history", "O%27Reilly"])
            out.append(access("GET", f"/books/search?q={q}", 422))
        elif roll < 0.80:
            out.append(access("GET", "/health", 200))
        elif roll < 0.90:
            out.append(
                f"{stamp('DEBUG', 'app.db')} sqlite3.connect path=/data/bookshelf.db "
                f"pool_size=1 wal=off pid={rng.randint(7, 9)}"
            )
        elif roll < 0.95:
            out.append(
                f"{stamp('INFO', 'app.metrics')} rss_mb={rng.randint(80, 140)} open_fds={rng.randint(20, 60)} "
                f"threads={rng.randint(4, 12)} gc_gen0={rng.randint(100, 900)}"
            )
        else:
            out.append(f"{stamp('WARNING', 'app.cache')} cache miss ratio high: {rng.uniform(0.3, 0.9):.2f}")
        if extra_noise:
            noise = noise_rng.random()
            if noise < 0.04:
                out.append(
                    f"{stamp('ERROR', 'app.metrics')} Failed to push metrics to http://pushgateway:9091"
                )
                out.extend(external)
            elif noise < 0.12:
                out.append(
                    f"{stamp('WARNING', 'app.db')} slow query {noise_rng.randint(300, 2500)}ms: "
                    "SELECT * FROM books ORDER BY id"
                )
            elif noise < 0.22:
                out.append(
                    f"{stamp('INFO', 'app.worker')} reindex job finished in {noise_rng.uniform(0.5, 9):.1f}s "
                    f"items={noise_rng.randint(40, 400)} queue_depth={noise_rng.randint(0, 30)}"
                )
        if len(out) > n_lines - 3:  # 3 header lines; never cut a block (e.g. a traceback) in half
            del out[before:]
            break
    while len(out) < n_lines - 3:
        out.append(access("GET", "/health", 200))
    header = [
        f"{datetime(2026, 11, 28, 8, 59, 58):%Y-%m-%d %H:%M:%S},001 INFO     [uvicorn.error] Started server process [7]",
        f"{datetime(2026, 11, 28, 8, 59, 58):%Y-%m-%d %H:%M:%S},002 INFO     [uvicorn.error] Waiting for application startup.",
        f"{datetime(2026, 11, 28, 8, 59, 59):%Y-%m-%d %H:%M:%S},310 INFO     [uvicorn.error] Uvicorn running on http://0.0.0.0:8000",
    ]
    return "\n".join(header + out) + "\n"


def prepare_workdir(workdir: Path, log_lines: int = 500, extra_noise: bool = False) -> None:
    shutil.copytree(FIXTURE, workdir, ignore=shutil.ignore_patterns("__pycache__"))
    log = generate_server_log(workdir / "app", n_lines=log_lines, extra_noise=extra_noise)
    (workdir / "server.log").write_text(log)


# --------------------------------------------------------------------------- running


@dataclass
class RunResult:
    harness: str
    run: int
    workdir: str
    exit_code: int | None
    wall_s: float
    log_lines: int = 500
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    peak_prompt_tokens: int = 0
    summary_calls: int = 0
    compactions: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    blocked_calls: int = 0
    skills_loaded: list[str] = field(default_factory=list)
    skill_tools_used: list[str] = field(default_factory=list)
    own_tests_passed: int = 0
    own_tests_failed: int = 0
    acceptance_passed: int = 0
    acceptance_total: int = 0
    per_call_prompt: list[int] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def success(self) -> bool:
        return self.acceptance_total > 0 and self.acceptance_passed == self.acceptance_total


def _env_for_run(log_file: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["AGENT_LOG_FILE"] = str(log_file)
    # The agents' `python`/`pytest` must be the interpreter that has fastapi/httpx installed.
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    env.pop("VIRTUAL_ENV", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_harness(
    harness: str,
    run: int,
    out_dir: Path,
    task: str,
    timeout: int,
    log_lines: int = 500,
    extra_noise: bool = False,
) -> RunResult:
    # Isolated temp dir outside the repo: the agent must not be able to `ls ..` into the hidden
    # acceptance tests or into the other harness's solution.
    workdir = Path(tempfile.mkdtemp(prefix=f"bench_{harness}_{run}_")) / "bookshelf"
    prepare_workdir(workdir, log_lines, extra_noise)
    log_file = out_dir / f"{harness}_{run}.usage.jsonl"
    transcript = out_dir / f"{harness}_{run}.transcript.txt"
    print(f"\n▶ {harness} run {run}: {workdir}", flush=True)
    start = time.monotonic()
    exit_code: int | None
    with transcript.open("w", encoding="utf-8") as tf:
        try:
            proc = subprocess.run(
                [sys.executable, str(HARNESSES[harness]), task],
                cwd=workdir,
                env=_env_for_run(log_file),
                stdout=tf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            exit_code = None
            tf.write(f"\n[benchmark] TIMEOUT after {timeout}s\n")
    result = RunResult(harness, run, str(workdir), exit_code, round(time.monotonic() - start, 1), log_lines)
    apply_usage(result, log_file)
    evaluate(result, workdir)
    print(
        f"  exit={exit_code} calls={result.llm_calls} prompt={result.prompt_tokens} "
        f"acceptance={result.acceptance_passed}/{result.acceptance_total} wall={result.wall_s}s",
        flush=True,
    )
    return result


def apply_usage(result: RunResult, log_file: Path) -> None:
    if not log_file.exists():
        return
    for line in log_file.read_text().splitlines():
        rec: dict[str, Any] = json.loads(line)
        event = rec.get("event")
        if event in ("llm_call", "summary_call"):
            result.llm_calls += 1
            result.summary_calls += event == "summary_call"
            result.prompt_tokens += int(rec.get("prompt_tokens") or 0)
            result.completion_tokens += int(rec.get("completion_tokens") or 0)
            result.cached_tokens += int(rec.get("cached_tokens") or 0)
            if event == "llm_call":
                result.per_call_prompt.append(int(rec.get("prompt_tokens") or 0))
        elif event == "compaction":
            result.compactions += 1
        elif event == "tool":
            result.tool_calls += 1
            result.tool_errors += not rec.get("ok", True)
            result.blocked_calls += bool(rec.get("blocked"))
            detail = rec.get("detail")
            if detail and rec.get("ok", True):
                bucket = result.skills_loaded if rec.get("name") == "load_skill" else result.skill_tools_used
                if detail not in bucket:
                    bucket.append(detail)
    result.peak_prompt_tokens = max(result.per_call_prompt, default=0)


_SUMMARY_RE = re.compile(r"(\d+) (passed|failed|error|errors)")


def _pytest_counts(workdir: Path, target: str) -> tuple[int, int]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", target, "-q", "-p", "no:cacheprovider", "--no-header"],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=600,
        env=_env_for_run(Path(os.devnull)),
    )
    tail = proc.stdout.strip().splitlines()[-1:] or [""]
    counts = {k: int(n) for n, k in _SUMMARY_RE.findall(tail[0])}
    passed = counts.get("passed", 0)
    failed = counts.get("failed", 0) + counts.get("error", 0) + counts.get("errors", 0)
    return passed, failed


def evaluate(result: RunResult, workdir: Path) -> None:
    if (workdir / "tests").is_dir():
        result.own_tests_passed, result.own_tests_failed = _pytest_counts(workdir, "tests")
    shutil.copytree(ACCEPTANCE, workdir / "_acceptance", dirs_exist_ok=True)
    passed, failed = _pytest_counts(workdir, "_acceptance")
    result.acceptance_passed = passed
    # A collection error (e.g. app.main does not import) still counts the whole suite as failed.
    expected = _count_acceptance_tests()
    result.acceptance_total = max(passed + failed, expected)


def _count_acceptance_tests() -> int:
    proc = subprocess.run(
        # `-o addopts=` neutralizes the repo's pytest addopts (-q + -q = -qq hides node ids).
        [
            sys.executable,
            "-m",
            "pytest",
            str(ACCEPTANCE),
            "--collect-only",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
        ],
        cwd=FIXTURE,
        capture_output=True,
        text=True,
        env=_env_for_run(Path(os.devnull)),
    )
    return sum(1 for line in proc.stdout.splitlines() if "::" in line)


# --------------------------------------------------------------------------- reporting


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def render_markdown(results: list[RunResult]) -> str:
    rows = [
        "| harness | run | exit | success | acceptance | own tests | LLM calls | prompt tok | completion tok "
        "| cached tok | cache hit | peak ctx | compactions | tool errors | blocked | skills loaded | wall, s |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        rows.append(
            f"| {r.harness} | {r.run} | {r.exit_code} | {'✅' if r.success else '❌'} "
            f"| {r.acceptance_passed}/{r.acceptance_total} | {r.own_tests_passed}✔ {r.own_tests_failed}✘ "
            f"| {r.llm_calls} | {r.prompt_tokens:,} | {r.completion_tokens:,} | {r.cached_tokens:,} "
            f"| {r.cached_tokens / r.prompt_tokens if r.prompt_tokens else 0:.0%} "
            f"| {r.peak_prompt_tokens:,} | {r.compactions} "
            f"| {f'{r.tool_errors}/{r.tool_calls}' if r.harness != 'baseline' else 'n/a'} "
            f"| {r.blocked_calls if r.harness != 'baseline' else 'n/a'} "
            f"| {', '.join(r.skills_loaded) if r.harness != 'baseline' else 'n/a'} | {r.wall_s} |"
        )
    summary = [
        "",
        "| harness | runs | success rate | mean acceptance | mean total tokens | mean peak ctx | mean LLM calls |",
        "|---|---|---|---|---|---|---|",
    ]
    for h in HARNESSES:
        rs = [r for r in results if r.harness == h]
        if not rs:
            continue
        acc = _mean([r.acceptance_passed / r.acceptance_total for r in rs if r.acceptance_total])
        summary.append(
            f"| {h} | {len(rs)} | {_mean([float(r.success) for r in rs]):.0%} | {acc:.0%} "
            f"| {_mean([float(r.total_tokens) for r in rs]):,.0f} "
            f"| {_mean([float(r.peak_prompt_tokens) for r in rs]):,.0f} "
            f"| {_mean([float(r.llm_calls) for r in rs]):.1f} |"
        )
    return "## Per run\n\n" + "\n".join(rows) + "\n\n## Summary\n" + "\n".join(summary) + "\n"


def render_charts(results: list[RunResult], out_dir: Path) -> list[Path]:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not installed: skipping charts")
        return []

    charts = []
    for title, fname, transform in (
        ("Prompt size per LLM call (context window usage)", "context_per_call.png", lambda xs: xs),
        ("Cumulative prompt tokens", "cumulative_prompt_tokens.png", _cumsum),
    ):
        fig, ax = plt.subplots(figsize=(9, 4.5), dpi=120)
        for r in results:
            ys = transform(r.per_call_prompt)
            if not ys:
                continue
            label = f"{r.harness} #{r.run}"
            ax.plot(
                range(1, len(ys) + 1),
                ys,
                color=COLORS[r.harness],
                linewidth=2,
                label=label,
                alpha=1.0 if r.run == 1 else 0.5,
            )
            ax.annotate(
                label,
                (len(ys), ys[-1]),
                xytext=(4, 0),
                textcoords="offset points",
                fontsize=8,
                color="#191919",
                va="center",
            )
        ax.set_title(title, loc="left", fontsize=11, color="#191919")
        ax.set_xlabel("LLM call #", color="#666666")
        ax.set_ylabel("tokens", color="#666666")
        ax.grid(axis="y", color="#e6e6e6", linewidth=0.8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color("#bdbdbd")
        ax.tick_params(colors="#666666")
        ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v / 1000:.0f}k"))
        ax.legend(frameon=False, fontsize=9)
        fig.tight_layout()
        path = out_dir / fname
        fig.savefig(path)
        plt.close(fig)
        charts.append(path)
    return charts


def _cumsum(xs: list[int]) -> list[int]:
    out, total = [], 0
    for x in xs:
        total += x
        out.append(total)
    return out


def write_report(results: list[RunResult], out_dir: Path) -> None:
    payload = [{**asdict(r), "success": r.success, "total_tokens": r.total_tokens} for r in results]
    (out_dir / "results.json").write_text(json.dumps(payload, indent=2))
    md = render_markdown(results)
    charts = render_charts(results, out_dir)
    md += "".join(f"\n![{c.stem}]({c.name})\n" for c in charts)
    (out_dir / "results.md").write_text(md)
    print("\n" + md)
    print(f"Report: {out_dir / 'results.md'}")


def load_results(out_dir: Path) -> list[RunResult]:
    data = json.loads((out_dir / "results.json").read_text())
    return [RunResult(**{k: v for k, v in d.items() if k not in ("success", "total_tokens")}) for d in data]


def archive_previous_attempt(out_dir: Path, harness: str, run: int) -> None:
    current = [p for p in out_dir.glob(f"{harness}_{run}.*") if ".attempt" not in p.name]
    if not current:
        return
    n = 1 + len({p.name.split(".")[1] for p in out_dir.glob(f"{harness}_{run}.attempt*")})
    for p in current:
        p.rename(p.with_name(p.name.replace(f"{harness}_{run}.", f"{harness}_{run}.attempt{n}.", 1)))


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--harness", choices=[*HARNESSES, "both"], default="both")
    parser.add_argument("--timeout", type=int, default=3600, help="per-run timeout, seconds")
    parser.add_argument("--log-lines", type=int, default=3000, help="size of the generated server.log")
    parser.add_argument(
        "--no-extra-noise",
        action="store_true",
        help="base log only (reproduces the 500-line log of runs 1-2)",
    )
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--report", type=Path, default=None, help="only rebuild the report of a finished run")
    parser.add_argument(
        "--reevaluate", action="store_true", help="with --report: re-run pytest in the workdirs"
    )
    ns = parser.parse_args()

    if ns.report:
        results = load_results(ns.report.resolve())
        if ns.reevaluate:
            for r in results:
                if Path(r.workdir).is_dir():
                    r.own_tests_passed = r.own_tests_failed = r.acceptance_passed = r.acceptance_total = 0
                    evaluate(r, Path(r.workdir))
        write_report(results, ns.report.resolve())
        (ns.report.resolve() / "results.json").write_text(
            json.dumps(
                [{**asdict(r), "success": r.success, "total_tokens": r.total_tokens} for r in results],
                indent=2,
            )
        )
        return 0

    # Absolute: AGENT_LOG_FILE is passed to harnesses that run with cwd=<temp workdir>.
    out_dir = (ns.out or ROOT / "runs" / datetime.now().strftime("%Y%m%d_%H%M%S")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    task = TASK.read_text()
    harnesses = list(HARNESSES) if ns.harness == "both" else [ns.harness]
    # Re-running into an existing --out dir replaces only the re-run (harness, run) pairs, so e.g.
    # a fixed agent can be compared against the same baseline run. Old files are kept as attempts.
    results = load_results(out_dir) if (out_dir / "results.json").exists() else []
    for run in range(1, ns.runs + 1):
        for harness in harnesses:  # baseline first, then the new agent, on identical inputs
            results = [r for r in results if (r.harness, r.run) != (harness, run)]
            archive_previous_attempt(out_dir, harness, run)
            results.append(
                run_harness(harness, run, out_dir, task, ns.timeout, ns.log_lines, not ns.no_extra_noise)
            )
            (out_dir / "results.json").write_text(json.dumps([asdict(r) for r in results], indent=2))
    write_report(results, out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
