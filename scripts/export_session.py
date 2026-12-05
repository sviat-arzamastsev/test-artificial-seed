"""Export a Claude Code session transcript (JSONL) to a readable, redacted Markdown log.

Usage: python scripts/export_session.py <session.jsonl> <out.md> [--redact WORD ...]

Keeps user messages, assistant text, tool calls (name + truncated input) and truncated tool
results; drops hidden reasoning and internal records. Redacts e-mails, API keys/tokens and the
home directory.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

_REDACTIONS = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "<api-key>"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{16,}"), r"\1<token>"),
    (re.compile(r"/home/[^/\s]+"), "~"),
]


def redact(text: str) -> str:
    for rx, repl in _REDACTIONS:
        text = rx.sub(repl, text)
    return text


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}\n… [{len(text) - limit} chars truncated]"


def fence(text: str) -> str:
    return "````text\n" + text.replace("````", "``​``") + "\n````"


def render(records: list[dict[str, Any]]) -> str:
    out = [
        "# Agent session transcript",
        "",
        "Exported from the Claude Code session log (redacted, tool I/O truncated).",
        "",
    ]
    for r in records:
        kind, msg = r.get("type"), r.get("message") or {}
        content = msg.get("content")
        if kind == "user" and isinstance(content, str):
            if content.lstrip().startswith("<task-notification>"):
                summary = re.search(r"<summary>(.*?)</summary>", content, re.S)
                out.append(
                    f"> _background event: {redact(summary.group(1).strip()) if summary else 'task notification'}_\n"
                )
            else:
                out += ["## 👤 User", "", redact(content.strip()), ""]
        elif kind == "user" and isinstance(content, list):
            for block in content:
                if block.get("type") == "tool_result":
                    body = block.get("content")
                    if isinstance(body, list):
                        body = "\n".join(b.get("text", "") for b in body if isinstance(b, dict))
                    out += [
                        "<details><summary>tool result</summary>",
                        "",
                        fence(clip(redact(str(body or "")), 1500)),
                        "</details>",
                        "",
                    ]
        elif kind == "assistant" and isinstance(content, list):
            for block in content:
                if block.get("type") == "text" and block.get("text", "").strip():
                    out += ["### 🤖 Agent", "", redact(block["text"].strip()), ""]
                elif block.get("type") == "tool_use":
                    args = json.dumps(block.get("input", {}), ensure_ascii=False, indent=1)
                    out += [f"**🔧 {block.get('name')}**", "", fence(clip(redact(args), 1200)), ""]
    return "\n".join(out) + "\n"


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2:
        print(__doc__)
        return 1
    src, dst = Path(args[0]), Path(args[1])
    if "--redact" in args:  # extra private words (user names, hosts, ...)
        for word in args[args.index("--redact") + 1 :]:
            _REDACTIONS.append((re.compile(re.escape(word), re.I), "<redacted>"))
    records = [json.loads(line) for line in src.read_text(encoding="utf-8").splitlines() if line.strip()]
    dst.write_text(render(records), encoding="utf-8")
    print(f"wrote {dst} ({dst.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
