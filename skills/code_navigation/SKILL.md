---
name: code_navigation
description: Getting oriented in an unfamiliar codebase cheaply - repository map, finding definitions and usages, targeted reading.
triggers: codebase, unfamiliar code, refactor, refactoring, rename, usages, definition, navigate
activate_cmd: \bgrep\s+-[a-zA-Z]*[rR]|\bfind\s+\.|\brg\s
---
## Orient before reading
1. `repo_map` tool: files with their top-level classes/functions (Python) and sizes — one
   compact call instead of reading files one by one.
2. Read only what you need: `read_file` with `offset`/`limit` around the relevant lines.

## Find things
- Definitions and usages of a name: `find_symbol` tool (word-boundary match, with line numbers).
- Text search: `grep -rn --include='*.py' 'pattern' .` (exclude `.venv`, `node_modules`, caches).
- Files by name: `find . -name '*.sql' -not -path './.venv/*'`.

## Before changing a symbol
- List all usages first (`find_symbol`); update definition and call sites together;
  run the tests afterwards.
