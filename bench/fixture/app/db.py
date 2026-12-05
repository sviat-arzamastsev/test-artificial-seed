"""Database helpers for the bookshelf service."""
import sqlite3

from app.schemas import Book

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    year INTEGER
);
"""


def connect(db_path):
    return sqlite3.connect(db_path)


def init_db(db_path):
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    conn.close()


def row_to_book(row):
    return Book(id=row[0], title=row[1], author=row[2], year=row[3])
