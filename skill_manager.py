"""Dynamic skill loading.

Only a compact, deterministic index (name + one-line description per skill) goes into the
system prompt. The full instructions and any extra tools of a skill are revealed when the model
calls `load_skill`: they are returned as that call's *tool result*, i.e. appended to the end of
the conversation. The system prompt and the `tools` list therefore never change, which keeps
the KV-cache prefix valid.

Skill tools are invoked through one stable meta-tool, `skill_tool(name, arguments)`, so the
OpenAI `tools` array stays the same for the whole session.

Models often skip optional steps such as loading a skill, so two deterministic aids exist:
  * `suggest(task)` matches the `triggers` keywords of every skill against the task; the agent
    puts the matches into the first user message (fixed for the whole session => cache-safe);
  * calling a tool of a not-yet-loaded skill auto-loads that skill instead of failing.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from compaction import SKILL_RESULT_PREFIX
from tools import ToolContext, ToolError, ToolSpec, validate_args


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path
    triggers: tuple[str, ...] = ()
    tools: list[ToolSpec] = field(default_factory=list, compare=False)

    @property
    def body(self) -> str:
        return _split_frontmatter((self.directory / "SKILL.md").read_text(encoding="utf-8"))[1].strip()


def _import_tools(name: str, directory: Path) -> list[ToolSpec]:
    tools_py = directory / "tools.py"
    if not tools_py.exists():
        return []
    spec = importlib.util.spec_from_file_location(f"skill_tools_{name}", tools_py)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {tools_py}")
    module = importlib.util.module_from_spec(spec)
    # Registered before exec: dataclasses (and pickling) look the module up in sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return list(getattr(module, "TOOLS", []))


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse a minimal `---\\nkey: value\\n---` header (no YAML dependency)."""
    if not text.startswith("---"):
        return {}, text
    header, sep, body = text[3:].partition("\n---")
    if not sep:
        return {}, text
    meta: dict[str, str] = {}
    for line in header.strip().splitlines():
        key, colon, value = line.partition(":")
        if colon:
            meta[key.strip()] = value.strip().strip("\"'")
    return meta, body.lstrip("-\n")


def discover_skills(skills_dir: Path) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        meta, _ = _split_frontmatter(skill_md.read_text(encoding="utf-8"))
        name = meta.get("name") or skill_md.parent.name
        triggers = tuple(t.strip().lower() for t in meta.get("triggers", "").split(",") if t.strip())
        # Importing tool modules is cheap; *context* laziness is what matters, and it is preserved.
        tools = _import_tools(name, skill_md.parent)
        skills[name] = Skill(name, meta.get("description", ""), skill_md.parent, triggers, tools)
    return skills


class SkillManager:
    def __init__(self, skills_dir: Path) -> None:
        self.skills = discover_skills(skills_dir)
        self.loaded: dict[str, list[ToolSpec]] = {}  # insertion order == load order
        self._owner = {t.name: s.name for s in self.skills.values() for t in s.tools}

    # ------------------------------------------------------------------ system prompt / task

    def index_text(self) -> str:
        """Deterministic skill index for the (static) system prompt."""
        if not self.skills:
            return "(no skills available)"
        return "\n".join(
            f"- {s.name}: {s.description}" for s in sorted(self.skills.values(), key=lambda s: s.name)
        )

    def suggest(self, task: str) -> list[str]:
        """Skills whose trigger keywords occur in the task (whole-word, case-insensitive)."""
        text = task.lower()
        return [
            s.name
            for s in sorted(self.skills.values(), key=lambda s: s.name)
            if any(re.search(rf"(?<![\w]){re.escape(t)}(?![\w])", text) for t in s.triggers)
        ]

    # ------------------------------------------------------------------ meta-tools

    def load(self, name: str) -> str:
        skill = self.skills.get(name)
        if skill is None:
            raise ToolError(f"unknown skill '{name}'. Available: {', '.join(sorted(self.skills))}")
        # Re-loading returns the full text again: the earlier copy may have been elided by compaction.
        self.loaded.setdefault(name, skill.tools)
        return self.render(name)

    def render(self, name: str) -> str:
        skill = self.skills[name]
        parts = [f"{SKILL_RESULT_PREFIX} {name}\n\n{skill.body}"]
        if skill.tools:
            parts.append(
                "\n## Tools provided by this skill\nCall them via skill_tool(name=..., arguments={...})."
            )
            for t in skill.tools:
                params = json.dumps(t.parameters, ensure_ascii=False, sort_keys=True)
                parts.append(f"- {t.name}: {t.description}\n  parameters: {params}")
        return "\n".join(parts)

    def find_tool(self, name: str) -> ToolSpec | None:
        """A tool of a *loaded* skill."""
        for tools in self.loaded.values():
            for t in tools:
                if t.name == name:
                    return t
        return None

    def owner_of(self, tool_name: str) -> str | None:
        return self._owner.get(tool_name)

    def call_tool(self, ctx: ToolContext, name: str, arguments: object) -> str:
        note = ""
        tool = self.find_tool(name)
        if tool is None:
            owner = self.owner_of(name)
            if owner is None:
                known = sorted(self._owner)
                raise ToolError(f"unknown skill tool '{name}'. Skill tools: {', '.join(known) or 'none'}")
            # Deterministic recovery instead of an error round-trip: load the owning skill.
            self.loaded.setdefault(owner, self.skills[owner].tools)
            tool = self.find_tool(name)
            assert tool is not None
            note = f"[HARNESS] auto-loaded skill '{owner}'; call load_skill('{owner}') to read its instructions.\n"
        if isinstance(arguments, str):  # lenient: arguments passed as a JSON string
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError as e:
                raise ToolError(f"skill_tool.arguments must be a JSON object: {e}") from e
        problems = validate_args(tool.parameters, arguments)
        if problems:
            raise ToolError(f"invalid arguments for {name}: {'; '.join(problems)}")
        assert isinstance(arguments, dict)
        return note + tool.fn(ctx, **arguments)

    def pinned_context(self) -> str:
        """Compact reminder re-injected after summarization: skill names + tool schemas only.

        Full instructions are NOT pinned (they would eat a small window on every compaction);
        the model can call load_skill again to get them back.
        """
        if not self.loaded:
            return ""
        lines = [
            "Full instructions of these skills were compacted away; call load_skill(name) again "
            "if you need them. Their tools stay callable via skill_tool."
        ]
        for name, tools in self.loaded.items():
            lines.append(f"- {name}")
            for t in tools:
                params = json.dumps(t.parameters, ensure_ascii=False, sort_keys=True)
                lines.append(f"  - tool {t.name}: {t.description} parameters: {params}")
        return "\n".join(lines)

    def meta_tools(self) -> list[ToolSpec]:
        def _load(ctx: ToolContext, name: str) -> str:
            return self.load(name)

        def _call(ctx: ToolContext, name: str, arguments: object = None) -> str:
            return self.call_tool(ctx, name, arguments if arguments is not None else {})

        names = sorted(self.skills)
        return [
            ToolSpec(
                "load_skill",
                "Load a skill from the index in the system prompt: returns its instructions and the extra "
                "tools it provides. Load a skill before doing work in its area.",
                {
                    "type": "object",
                    "properties": {"name": {"type": "string", "enum": names}},
                    "required": ["name"],
                },
                _load,
            ),
            ToolSpec(
                "skill_tool",
                "Call a tool provided by a skill. `name` is the tool name, `arguments` its JSON arguments.",
                {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
                    "required": ["name"],
                },
                _call,
            ),
        ]
