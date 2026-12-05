---
name: git_workflow
description: Git conventions - repo setup, .gitignore, atomic commits, branching, merging, conflict resolution, history inspection.
triggers: git, commit, commits, branch, merge, rebase, conflict, conflicts, repository, version control
activate_cmd: \bgit\s+(init|add|commit|merge|rebase|status|log|diff)\b
activate_path: (^|/)\.gitignore$
---
## Setup
- New repo: `git init -b main`; create `.gitignore` BEFORE the first `git add`.
  Typical Python entries: `__pycache__/`, `*.py[oc]`, `.venv/`, `.pytest_cache/`, `.mypy_cache/`,
  `.ruff_cache/`, `*.egg-info/`, `.env`, build artifacts, local databases (`*.db`, `*.sqlite*`).
- No identity configured (`Please tell me who you are`)? Set it locally, never globally:
  `git config user.email "agent@example.com" && git config user.name "Coding Agent"`.

## Commits
- Conventional subject: `feat:`, `fix:`, `test:`, `refactor:`, `docs:`, `chore:`; imperative,
  <= 72 chars. The body explains *why* (e.g. the root cause of a bug), not *what*.
- One logical change per commit (separate bug fixes from features from formatting).
- Before committing: `git status --short`, `git diff --stat`; stage explicit paths when unsure.
- Never commit secrets, generated files, caches or local data. Remove an accidentally tracked
  file with `git rm --cached <file>` and add it to `.gitignore`.
- Run the test suite before committing.

## Branching & merging
- Non-trivial work on a branch: `git switch -c feat/<topic>`; merge with
  `git switch main && git merge --no-ff feat/<topic>`.
- Do not rewrite shared history; never force-push (blocked by the harness).

## Conflicts
1. `git status` -> files marked "both modified".
2. Resolve each `<<<<<<<` / `=======` / `>>>>>>>` block, usually keeping both intents.
3. `git diff --check` and `grep -rn '^<<<<<<<\|^>>>>>>>' .` must find no markers.
4. Run tests, `git add <files>`, then `git commit` / `git rebase --continue`.
5. Abort if needed: `git merge --abort` / `git rebase --abort`.

## History (always non-interactive)
`git log --oneline -n 20`, `git show --stat HEAD`, `git diff HEAD~1 -- <path>`,
`git blame -L <from>,<to> <path>`, `git log -S '<text>' --oneline` (when was it introduced).
