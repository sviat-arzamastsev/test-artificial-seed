"""Minimal coding agent loop — one tool: bash.

BASELINE for the benchmark. This is the original script; the only changes are:
  * LLM config is read from `.env` instead of hard-coded constants;
  * every LLM call appends a usage record to AGENT_LOG_FILE (same format as agent.py);
  * API-compatibility config (same as agent.py): LLM_TOKEN_PARAM (newer OpenAI models need
    "max_completion_tokens"), LLM_TEMPERATURE (empty => not sent; reasoning models accept only
    the default) and LLM_EXTRA_BODY (JSON merged into the request, e.g. reasoning_effort).
    Defaults reproduce the original request exactly.
Do not improve the agent logic here — it is the "before" in the before/after comparison.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

LLM_BASE_URL = os.environ["LLM_BASE_URL"].rstrip("/")
LLM_API_KEY = os.environ["LLM_API_KEY"]
LLM_MODEL = os.environ["LLM_MODEL"]
LLM_HEADERS = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {LLM_API_KEY}",
    **json.loads(os.environ.get("LLM_HEADERS") or "{}"),
}
MAX_TURNS = 1000
LLM_TOKEN_PARAM = os.environ.get("LLM_TOKEN_PARAM", "max_tokens").strip() or "max_tokens"
_temperature = os.environ.get("LLM_TEMPERATURE", "0.1").strip()
LLM_TEMPERATURE = float(_temperature) if _temperature else None
LLM_EXTRA_BODY = json.loads(os.environ.get("LLM_EXTRA_BODY") or "{}")
AGENT_LOG_FILE = os.environ.get("AGENT_LOG_FILE")

SYSTEM_PROMPT = """\
You are a coding agent. Your job is to help the user with programming tasks.

You have access to ONE tool: `bash` — which executes shell commands and returns stdout/stderr.

Workflow:
1. Plan what needs to be done.
2. Use `bash` to read files, run commands, write code, etc.
3. After gathering enough information or completing the task, give your final answer in natural language.
4. To finish, reply with a regular message (no tool call).

Be concise. Explain what you're doing before each command."""

LLM_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Execute a shell command and return the output.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "The bash command to execute."}},
                "required": ["command"],
            },
        },
    }
]


def log_usage(usage: dict[str, object], n_messages: int) -> None:
    """Benchmark instrumentation: one JSON line per LLM call."""
    if not AGENT_LOG_FILE:
        return
    details = usage.get("prompt_tokens_details") or {}
    record = {
        "ts": time.time(),
        "event": "llm_call",
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "cached_tokens": details.get("cached_tokens", 0) if isinstance(details, dict) else 0,
        "n_messages": n_messages,
    }
    with open(AGENT_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def run_bash(command: str) -> str:
    try:
        command_result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=120)
        out = command_result.stdout + (f"\nSTDERR:\n{command_result.stderr}" if command_result.stderr else "")
        return f"Exit code: {command_result.returncode}\n{out}"
    except subprocess.TimeoutExpired:
        return "Error: command timed out after 120s"


def call_tool(name: str, arguments: dict) -> str:
    func = {"bash": run_bash}.get(name)
    if not func:
        return f"Error: unknown tool '{name}'"
    try:
        return func(**arguments)
    except Exception as e:
        return f"Error calling {name}: {e}"


def call_llm(messages):
    payload = {
        **LLM_EXTRA_BODY,
        "model": LLM_MODEL,
        "messages": messages,
        "tools": LLM_TOOLS,
        "tool_choice": "auto",
        LLM_TOKEN_PARAM: 4096,
    }
    if LLM_TEMPERATURE is not None:
        payload["temperature"] = LLM_TEMPERATURE
    llm_http_response = requests.post(f"{LLM_BASE_URL}/chat/completions", json=payload, headers=LLM_HEADERS)
    llm_http_response.raise_for_status()
    body = llm_http_response.json()
    log_usage(body.get("usage") or {}, len(messages))
    msg = body["choices"][0]["message"]
    content = (msg.get("content") or "").strip()
    tool_calls = msg.get("tool_calls") or []
    return content, tool_calls


def agent_loop(user_message: str) -> None:
    messages: list[dict[str, object]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]
    for turn in range(1, MAX_TURNS + 1):
        print(f"\n{'=' * 60}\n🔄 Turn {turn}\n{'=' * 60}")
        content, tool_calls = call_llm(messages)
        if content:
            print(f"\n🤖 {content}")
        if not tool_calls:
            print("(no text output)" if not content else "")
            print("✅ Agent finished")
            return
        prefix = "\n" if content else ""
        for tool_call in tool_calls:
            function = tool_call["function"]["name"]
            arguments = json.loads(tool_call["function"]["arguments"])
            tool_call_id = tool_call["id"]
            print(f"{prefix}🔧 Tool: {function}({json.dumps(arguments, ensure_ascii=False)})")
            result = call_tool(function, arguments)
            print(f"   → {result[:500]}{'...' if len(result) > 500 else ''}")
            messages.append({"role": "assistant", "content": content or None, "tool_calls": [tool_call]})
            messages.append({"role": "tool", "tool_call_id": tool_call_id, "content": result})
    print(f"\n⚠️  Max turns ({MAX_TURNS}) reached. Stopping.")


if __name__ == "__main__":
    prompt = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else ""
    if not prompt.strip():
        print("No task provided. Exiting.")
        sys.exit(1)
    agent_loop(prompt)
