"""sqlite_migrations skill tools (read-only DB inspection)."""

from __future__ import annotations

import sqlite3

from tools import ToolContext, ToolError, ToolSpec


def _open_ro(ctx: ToolContext, db_path: str) -> sqlite3.Connection:
    path = ctx.resolve(db_path)
    if not path.exists():
        raise ToolError(f"database not found: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _sqlite_schema(ctx: ToolContext, db_path: str) -> str:
    with _open_ro(ctx, db_path) as conn:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type, name"
        )
        out = [f"-- {t} {n}\n{sql};" for t, n, sql in rows]
    return ctx.clip("\n".join(out) or "(empty database)")


def _sqlite_query(ctx: ToolContext, db_path: str, sql: str, limit: int = 50) -> str:
    if not sql.lstrip().lower().startswith(("select", "with", "pragma", "explain")):
        raise ToolError(
            "only read-only queries (SELECT/WITH/PRAGMA/EXPLAIN) are allowed; use bash/python to write"
        )
    try:
        with _open_ro(ctx, db_path) as conn:
            cur = conn.execute(sql)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(limit + 1)
    except sqlite3.Error as e:
        raise ToolError(f"sqlite error: {e}") from e
    lines = [" | ".join(cols)] + [" | ".join(map(str, r)) for r in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"... (more than {limit} rows)")
    return ctx.clip("\n".join(lines))


TOOLS = [
    ToolSpec(
        "sqlite_schema",
        "Show CREATE statements of all tables/indexes in a SQLite file.",
        {"type": "object", "properties": {"db_path": {"type": "string"}}, "required": ["db_path"]},
        _sqlite_schema,
    ),
    ToolSpec(
        "sqlite_query",
        "Run a read-only SQL query on a SQLite file and return rows as a table.",
        {
            "type": "object",
            "properties": {
                "db_path": {"type": "string"},
                "sql": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["db_path", "sql"],
        },
        _sqlite_query,
    ),
]
