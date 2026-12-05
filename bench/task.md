You are working on `bookshelf`, a small FastAPI + SQLite service in the current directory
(code in `app/`). Production is unhealthy: `server.log` is the last server log (it contains
errors with stack traces). Python dependencies (fastapi, httpx, pytest) are already installed;
do not install packages and do not start a long-running server.

Do all of the following:

1. Investigate `server.log`, find the root cause of every distinct error and fix the bugs in
   `app/`. Also review the code for other bugs that the log hints at (wrong status codes,
   endpoints that never work, unsafe SQL, data that is not persisted).
2. Replace the ad-hoc `SCHEMA` with a migration system: a `migrations/` directory of numbered
   `.sql` files (`001_*.sql`, `002_*.sql`, ...) applied in order by `create_app`, with applied
   versions recorded in a `schema_migrations` table (column `version`). Calling `create_app`
   twice on the same database file must not fail or re-apply migrations.
3. Keep the factory `app.main.create_app(db_path: str) -> FastAPI` and implement this API:
   - `POST /books` body `{"title", "author", "year"?}` -> 201 with `{"id","title","author","year"}`;
     empty `title` or `author` -> 422.
   - `GET /books` (optional `?author=`, exact match) -> 200 list ordered by id.
   - `GET /books/search?q=` -> 200 list of books whose title contains `q`, case-insensitive;
     must work for any input, including quotes like `O'Reilly`.
   - `GET /books/{id}` -> 200, or 404 if it does not exist.
   - `DELETE /books/{id}` -> 204 (also deletes its reviews), or 404.
   - `POST /books/{id}/reviews` body `{"rating": 1..5, "text"}` -> 201 with
     `{"id","book_id","rating","text"}`; 404 if the book does not exist; 422 for a rating outside 1..5.
   - `GET /books/{id}/reviews` -> 200 list ordered by id, or 404 if the book does not exist.
   - `GET /books/{id}/stats` -> 200 `{"book_id", "review_count", "avg_rating"}` where
     `avg_rating` is rounded to 2 decimals, or `null` when there are no reviews; 404 for a missing book.
4. Write pytest unit tests in `tests/` covering every endpoint, the error cases and the
   migrations (at least 12 tests). Each test must use its own temporary database. All tests
   must pass when running `python -m pytest` from the project root.
5. Put the project under git: a `.gitignore` (no database files, caches or virtualenvs in git)
   and at least two meaningful commits (e.g. the bug fixes, then the new features).

Finish with a short report: each root cause you found in the log and how you fixed it.
