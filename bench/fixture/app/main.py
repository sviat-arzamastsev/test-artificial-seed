"""Bookshelf API: a tiny catalogue of books."""
from typing import Optional

from fastapi import FastAPI

from app import db
from app.schemas import Book, BookCreate


def create_app(db_path: str = "bookshelf.db") -> FastAPI:
    app = FastAPI(title="Bookshelf")
    app.state.db_path = db_path
    db.init_db(db_path)

    @app.post("/books", response_model=Book)
    def create_book(payload: BookCreate):
        conn = db.connect(app.state.db_path)
        cur = conn.execute(
            "INSERT INTO books (title, author, year) VALUES (?, ?, ?)",
            (payload.title, payload.author, payload.year),
        )
        book_id = cur.lastrowid
        conn.close()
        return Book(id=book_id, **payload.dict())

    @app.get("/books", response_model=list[Book])
    def list_books(author: Optional[str] = None):
        conn = db.connect(app.state.db_path)
        if author:
            rows = conn.execute("SELECT * FROM books WHERE writer = ?", (author,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM books").fetchall()
        conn.close()
        return [db.row_to_book(r) for r in rows]

    @app.get("/books/{book_id}", response_model=Book)
    def get_book(book_id: int):
        conn = db.connect(app.state.db_path)
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        conn.close()
        return db.row_to_book(row)

    @app.get("/books/search", response_model=list[Book])
    def search_books(q: str):
        conn = db.connect(app.state.db_path)
        rows = conn.execute(f"SELECT * FROM books WHERE title LIKE '%{q}%'").fetchall()
        conn.close()
        return [db.row_to_book(r) for r in rows]

    return app
