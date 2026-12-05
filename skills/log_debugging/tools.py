"""log_debugging skill tools: compact, deterministic, format-agnostic views over big log files."""

from __future__ import annotations

import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field

from tools import ToolContext, ToolError, ToolSpec

# Exception line of a Python traceback / Java ("java.lang.X: msg", "Caused by: ...") / JS ("TypeError: msg").
_EXC_LINE = re.compile(r"^(Caused by: )?([A-Za-z_$][\w.$]*(Error|Exception|Exit|Interrupt|Fault))(:.*)?$")
_TRACE_START = re.compile(r"Traceback \(most recent call last\)|Exception in thread")
_FRAME = re.compile(r"^\s+(at |File \")")
_LEVEL = re.compile(r"\b(ERROR|FATAL|CRITICAL|SEVERE)\b")
_HTTP = re.compile(r'"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (\S+) HTTP/[\d.]+"\s+(\d{3})')
_NORMALIZERS = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b"), "<ip>"),
    (re.compile(r"'[^']*'|\"[^\"]*\""), "<str>"),
    (re.compile(r"\d+"), "<n>"),
]
_TIMESTAMP = re.compile(r"^\S+[ T]\S+\s+")


def _normalize(text: str) -> str:
    for rx, repl in _NORMALIZERS:
        text = rx.sub(repl, text)
    return text.strip()


def _normalize_path(path: str) -> str:
    route, _, query = path.partition("?")
    route = re.sub(r"/\d+(?=/|$)", "/{n}", route)
    if query:  # keep parameter names, drop values
        route += "?" + "&".join(sorted(f"{kv.split('=', 1)[0]}=..." for kv in query.split("&") if kv))
    return route


@dataclass
class _Group:
    title: str
    lines: list[int] = field(default_factory=list)
    sample: list[str] = field(default_factory=list)


def _read_lines(ctx: ToolContext, path: str) -> list[str]:
    p = ctx.resolve(path)
    if not p.is_file():
        raise ToolError(f"log file not found: {p}")
    return p.read_text(encoding="utf-8", errors="replace").splitlines()


def _collect_traces(lines: list[str]) -> tuple[OrderedDict[str, _Group], set[int]]:
    """Stack traces grouped by normalized exception line; returns also the line indexes they cover."""
    groups: OrderedDict[str, _Group] = OrderedDict()
    covered: set[int] = set()
    i = 0
    while i < len(lines):
        starts_trace = _TRACE_START.search(lines[i]) or (
            _EXC_LINE.match(lines[i].strip()) and i + 1 < len(lines) and _FRAME.match(lines[i + 1])
        )
        if not starts_trace:
            i += 1
            continue
        j = i + 1
        while j < len(lines) and (_FRAME.match(lines[j]) or lines[j].startswith((" ", "\t", "Caused by"))):
            j += 1
        # Python: exception line comes after the frames; Java/JS: it is the first line.
        complete = j < len(lines) and bool(_EXC_LINE.match(lines[j].strip()))
        exc_idx = j if complete else i
        end = max(exc_idx, j - 1)
        exc = lines[exc_idx].strip()
        if (
            not complete and "Traceback (most recent call last)" in lines[i]
        ):  # Java/JS start lines carry the exception
            exc = "(incomplete traceback: no exception line, e.g. the log was cut)"
        g = groups.setdefault(_normalize(exc), _Group(exc))
        g.lines.append(i + 1)
        if not g.sample:
            g.sample = lines[i : end + 1]
        covered.update(range(i, end + 1))
        if (
            i > 0
            and _LEVEL.search(lines[i - 1])
            and re.search(r"exception|traceback|unhandled", lines[i - 1], re.I)
        ):
            covered.add(i - 1)  # an "ERROR ... Exception in ..." header line belongs to the trace
        i = end + 1
    return groups, covered


def _project_frames(trace: list[str]) -> list[str]:
    """Drop library frames (Python: the `File` line + its source line; Java/JS: `at` lines)."""
    out, skip_next = [], False
    for line in trace:
        if skip_next:
            skip_next = False
            continue
        if any(
            lib in line for lib in ("site-packages", "/lib/python", "node_modules", "at java.", "at jdk.")
        ):
            skip_next = line.lstrip().startswith('File "')
            continue
        out.append(line)
    return out


def _log_errors(ctx: ToolContext, path: str, max_groups: int = 10) -> str:
    lines = _read_lines(ctx, path)
    traces, covered = _collect_traces(lines)

    messages: OrderedDict[str, _Group] = OrderedDict()
    http: Counter[tuple[str, str, str]] = Counter()
    http_lines: dict[tuple[str, str, str], list[int]] = {}
    for i, line in enumerate(lines):
        if i in covered:
            continue
        m = _HTTP.search(line)
        if m and m.group(3)[0] in "45":
            key = (m.group(1), _normalize_path(m.group(2)), m.group(3))
            http[key] += 1
            http_lines.setdefault(key, []).append(i + 1)
        elif _LEVEL.search(line):
            msg = _TIMESTAMP.sub("", line)
            g = messages.setdefault(_normalize(msg), _Group(msg.strip()[:200]))
            g.lines.append(i + 1)

    out = [f"{path}: {len(lines)} lines"]
    out.append(f"\n## Stack traces: {sum(len(g.lines) for g in traces.values())} in {len(traces)} groups")
    for n, g in enumerate(list(traces.values())[:max_groups], 1):
        shown = ", ".join(map(str, g.lines[:8])) + (" ..." if len(g.lines) > 8 else "")
        out.append(f"[{n}] {g.title}\n    x{len(g.lines)} at lines {shown}")
        before = lines[max(g.lines[0] - 3, 0) : g.lines[0] - 1]
        if before:
            out.append("    preceding lines:\n" + "\n".join("      " + b[:200] for b in before))
        project_frames = _project_frames(g.sample)
        out.append(
            "    trace (library frames omitted):\n"
            + "\n".join("      " + s[:200] for s in project_frames[-12:])
        )
    out.append(
        f"\n## Other error lines: {sum(len(g.lines) for g in messages.values())} in {len(messages)} groups"
    )
    for g in list(messages.values())[:max_groups]:
        out.append(f"- x{len(g.lines)} (first at line {g.lines[0]}): {g.title}")
    out.append(f"\n## HTTP 4xx/5xx by endpoint: {sum(http.values())}")
    for (method, route, status), count in http.most_common(max_groups):
        ls = http_lines[(method, route, status)]
        out.append(
            f"- {status} {method} {route}: x{count} (lines {', '.join(map(str, ls[:5]))}{' ...' if len(ls) > 5 else ''})"
        )
    return ctx.clip("\n".join(out))


def _log_search(ctx: ToolContext, path: str, pattern: str, context: int = 0, max_matches: int = 30) -> str:
    lines = _read_lines(ctx, path)
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ToolError(f"invalid regex: {e}") from e
    hits = [i for i, line in enumerate(lines) if rx.search(line)]
    out = [f"{len(hits)} matching lines for /{pattern}/ in {path}"]
    for i in hits[:max_matches]:
        lo, hi = max(i - context, 0), min(i + context + 1, len(lines))
        block = [f"{k + 1:6d}{':' if k == i else '-'} {lines[k]}" for k in range(lo, hi)]
        out.append("\n".join(block) + ("\n--" if context else ""))
    if len(hits) > max_matches:
        out.append(f"... {len(hits) - max_matches} more matches (narrow the pattern)")
    return ctx.clip("\n".join(out))


TOOLS = [
    ToolSpec(
        "log_errors",
        "One-call log triage: stack traces (Python/Java/JS) grouped by exception, other ERROR lines grouped "
        "by normalized message, HTTP 4xx/5xx grouped by endpoint; counts, line numbers, samples.",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "max_groups": {"type": "integer"}},
            "required": ["path"],
        },
        _log_errors,
    ),
    ToolSpec(
        "log_search",
        "Regex search in a log file with optional context lines; output is bounded.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "pattern": {"type": "string"},
                "context": {"type": "integer"},
                "max_matches": {"type": "integer"},
            },
            "required": ["path", "pattern"],
        },
        _log_search,
    ),
]
