---
name: log_debugging
description: Triage of large application/server logs - grouping errors and stack traces (Python/Java/JS), HTTP error hotspots, mapping traces to root causes.
triggers: log, logs, server.log, stack trace, stacktrace, traceback, tracebacks, exception, exceptions, crash, 500, production, debug, debugging
activate_cmd: \.log\b|\bjournalctl\b
activate_path: \.log$
---
## Never dump a whole log into the context
1. Shape: `wc -l <log>`, `head -5 <log>` (format, timestamps, levels).
2. Overview in one call: `log_errors` tool — groups stack traces by normalized exception,
   groups other ERROR/FATAL lines by normalized message, and lists HTTP 4xx/5xx by endpoint,
   each with counts, line numbers and one sample.
3. Zoom in: `log_search` (regex + context lines) or `sed -n 'A,Bp' <log>` around a line number.
4. Time correlation: what happened right before the first occurrence (deploy, restart, config)?

## From a stack trace to the root cause
- Read bottom-up: the last line is the exception type + message; the innermost frame in
  *project* code (not site-packages / framework / JDK) is usually where the fix belongs.
- The access-log line next to a trace tells you which request (method + path + params) failed.
- Generic cause categories:
  - null/None dereference (`'NoneType' object is not ...`, NullPointerException,
    `Cannot read properties of undefined`) -> a missing existence check / unhandled empty result;
  - schema mismatch (`no such column`, `KeyError`, unknown field) -> code and data model diverged;
  - type/format errors (ValueError, TypeError, parsing) -> unvalidated input;
  - integrity/constraint errors -> missing uniqueness/foreign-key handling;
  - timeouts / locked / pool exhausted -> resource lifetime or concurrency bugs.
- Errors without traces count too: a cluster of 4xx/5xx on one endpoint often means a routing
  or validation bug.

## Verify the fix
Reproduce each distinct error with a test first (it fails), fix, re-run. Report every distinct
error group, its root cause and its fix.
