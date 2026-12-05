---
name: code_quality
description: Static analysis and refactoring hygiene - ruff (lint/format), mypy (types), fixing findings safely.
triggers: lint, linter, linting, ruff, mypy, flake8, type check, type hints, typing, refactor, refactoring, code quality, style, format
activate_cmd: \b(ruff|mypy|flake8|pylint|black)\b
---
## Run
- `lint` tool, or `ruff check <path>`, `ruff format --check <path>`, `mypy <path>`.
- Safe auto-fixes: `ruff check --fix <path>`, `ruff format <path>`; review the diff afterwards.
- A tool is not installed? Skip it and say so; don't install packages unless allowed.

## Common findings
- Unused import/variable (F401/F841): remove; keep `_` for intentionally unused values.
- Comparisons to None/True (E711/E712): `is None`, plain truthiness.
- Mutable default argument (B006): default to `None`, create inside.
- `raise X from e` inside `except` (B904) to keep the cause.
- mypy `Item "None" of "X | None"`: handle the None case — it is often a real bug.
- Avoid blanket `# type: ignore`; fix the type or narrow it.

## Refactoring safely
- Tests green before and after; behavior unchanged; one refactoring per commit.
- Small functions, explicit names, no dead or commented-out code, no duplicated logic.
- Don't mix reformatting of untouched files into a bug-fix change.
