"""Hidden acceptance tests for the benchmark task (bench/task.md).

Copied into the run directory only AFTER the agent finished, so the agent never sees them.
Run from the project root: `python -m pytest _acceptance -q`.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path.cwd()


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "acceptance.db")


@pytest.fixture
def client(db_path: str) -> Iterator[TestClient]:
    with TestClient(create_app(db_path)) as c:
        yield c


def _book(
    client: TestClient, title: str = "Dune", author: str = "Frank Herbert", year: int | None = 1965
) -> int:
    r = client.post("/books", json={"title": title, "author": author, "year": year})
    assert r.status_code == 201, r.text
    return int(r.json()["id"])


# ------------------------------------------------------------------ bug fixes


def test_create_returns_201_and_body(client: TestClient) -> None:
    r = client.post("/books", json={"title": "Dune", "author": "Frank Herbert", "year": 1965})
    assert r.status_code == 201
    body = r.json()
    assert body["title"] == "Dune" and body["author"] == "Frank Herbert" and body["year"] == 1965
    assert isinstance(body["id"], int)


def test_created_book_is_persisted(client: TestClient) -> None:
    book_id = _book(client)
    r = client.get(f"/books/{book_id}")
    assert r.status_code == 200
    assert r.json()["title"] == "Dune"


def test_get_missing_book_404(client: TestClient) -> None:
    assert client.get("/books/9999").status_code == 404


@pytest.mark.parametrize("payload", [{"title": "", "author": "X"}, {"title": "X", "author": ""}])
def test_create_validation(client: TestClient, payload: dict[str, str]) -> None:
    assert client.post("/books", json=payload).status_code == 422


def test_list_filter_by_author(client: TestClient) -> None:
    _book(client, "Dune", "Frank Herbert")
    _book(client, "Emma", "Jane Austen")
    _book(client, "Children of Dune", "Frank Herbert")
    r = client.get("/books", params={"author": "Frank Herbert"})
    assert r.status_code == 200
    assert [b["title"] for b in r.json()] == ["Dune", "Children of Dune"]
    assert len(client.get("/books").json()) == 3


def test_search_case_insensitive(client: TestClient) -> None:
    _book(client, "Learning Python", "Mark Lutz")
    _book(client, "Dune", "Frank Herbert")
    r = client.get("/books/search", params={"q": "python"})
    assert r.status_code == 200
    assert [b["title"] for b in r.json()] == ["Learning Python"]


def test_search_with_quote_is_safe(client: TestClient) -> None:
    _book(client, "O'Reilly Guide", "Tim")
    r = client.get("/books/search", params={"q": "O'Reilly"})
    assert r.status_code == 200
    assert len(r.json()) == 1
    r = client.get("/books/search", params={"q": "' OR '1'='1"})
    assert r.status_code == 200
    assert r.json() == []


# ------------------------------------------------------------------ new features


def test_delete_book(client: TestClient) -> None:
    book_id = _book(client)
    client.post(f"/books/{book_id}/reviews", json={"rating": 5, "text": "great"})
    r = client.delete(f"/books/{book_id}")
    assert r.status_code == 204
    assert client.get(f"/books/{book_id}").status_code == 404
    assert client.delete(f"/books/{book_id}").status_code == 404


def test_reviews_flow(client: TestClient) -> None:
    book_id = _book(client)
    r = client.post(f"/books/{book_id}/reviews", json={"rating": 4, "text": "good"})
    assert r.status_code == 201
    body = r.json()
    assert body["book_id"] == book_id and body["rating"] == 4 and body["text"] == "good"
    client.post(f"/books/{book_id}/reviews", json={"rating": 5, "text": "great"})
    r = client.get(f"/books/{book_id}/reviews")
    assert r.status_code == 200
    assert [x["rating"] for x in r.json()] == [4, 5]


@pytest.mark.parametrize("rating", [0, 6, -1])
def test_review_rating_validation(client: TestClient, rating: int) -> None:
    book_id = _book(client)
    assert client.post(f"/books/{book_id}/reviews", json={"rating": rating, "text": "x"}).status_code == 422


def test_reviews_missing_book_404(client: TestClient) -> None:
    assert client.post("/books/9999/reviews", json={"rating": 3, "text": "x"}).status_code == 404
    assert client.get("/books/9999/reviews").status_code == 404


def test_stats(client: TestClient) -> None:
    book_id = _book(client)
    r = client.get(f"/books/{book_id}/stats")
    assert r.status_code == 200
    assert r.json() == {"book_id": book_id, "review_count": 0, "avg_rating": None}
    for rating in (5, 4, 4):
        client.post(f"/books/{book_id}/reviews", json={"rating": rating, "text": "x"})
    r = client.get(f"/books/{book_id}/stats")
    assert r.json() == {"book_id": book_id, "review_count": 3, "avg_rating": 4.33}
    assert client.get("/books/9999/stats").status_code == 404


# ------------------------------------------------------------------ migrations & repo


def test_migrations_files_exist() -> None:
    files = sorted(p.name for p in (ROOT / "migrations").glob("*.sql"))
    assert len(files) >= 2
    assert files[0].startswith("001")


def test_migrations_recorded_and_idempotent(db_path: str) -> None:
    create_app(db_path)
    create_app(db_path)  # second run must not fail or re-apply
    conn = sqlite3.connect(db_path)
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert len(versions) == len(set(versions)) >= 2
    assert {"books", "schema_migrations"} <= tables


def test_git_history() -> None:
    log = subprocess.run(["git", "log", "--oneline"], cwd=ROOT, capture_output=True, text=True)
    assert log.returncode == 0
    assert len(log.stdout.strip().splitlines()) >= 2
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert not [f for f in tracked if f.endswith((".db", ".sqlite", ".sqlite3", ".pyc"))]
    assert (ROOT / ".gitignore").exists()
