---
name: sqlite_migrations
description: SQLite with Python sqlite3 - connections, transactions, parameterized queries, schema design, versioned SQL migrations.
triggers: sqlite, sqlite3, database, db, sql, migration, migrations, schema, table, query, queries
activate_cmd: \bsqlite3\b
activate_path: \.sql$|(^|/)migrations?/|\.(db|sqlite3?)$
activate_text: \bimport sqlite3\b|\bsqlite3\.connect\b
---
## Connections & transactions
- `conn = sqlite3.connect(path)`; `conn.row_factory = sqlite3.Row` to access columns by name.
- `PRAGMA foreign_keys = ON` per connection (it is OFF by default; ON DELETE CASCADE needs it).
- sqlite3 opens transactions implicitly: writes are lost unless you `commit()` (or use
  `with conn:` which commits on success and rolls back on error). Close connections.
- `:memory:` databases are per-connection; tests should use a file in a temp dir.

## Queries
- Always parameterize: `conn.execute("... WHERE col = ?", (value,))`. Never build SQL with
  f-strings/`%`/`+` from input (injection, broken quoting).
- `LIKE` with user input: pass the pattern as a parameter (`'%' || ? || '%'`); `instr(lower(a), lower(?))`
  is a simple case-insensitive substring test.
- `cur.lastrowid` after INSERT, `cur.rowcount` after UPDATE/DELETE (0 => nothing matched).
- `no such column/table` => the query and the schema disagree (typo, or a missing migration).
- Aggregates over zero rows return NULL (`AVG`, `MAX`) — handle it in code.

## Versioned migrations
- A directory of ordered, immutable SQL files: `NNN_description.sql`.
- A bookkeeping table (e.g. `schema_migrations(version TEXT PRIMARY KEY, applied_at ...)`).
- Runner: create the bookkeeping table if missing, read applied versions, apply the missing files
  in order, each together with its bookkeeping insert. Running it twice must be a no-op.
- `executescript()` commits any pending transaction first; keep each file self-contained.
- Never edit an applied migration — add a new one. Locate the directory relative to the code
  file (`Path(__file__)`), not the current working directory.

## Inspecting a database
`sqlite_schema` / `sqlite_query` tools (read-only), or `sqlite3 file.db '.schema'` if installed.
