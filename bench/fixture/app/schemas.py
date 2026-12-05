"""Pydantic schemas for the bookshelf service."""
from typing import Optional

from pydantic import BaseModel


class BookCreate(BaseModel):
    title: str
    author: str
    year: Optional[int] = None


class Book(BookCreate):
    id: int
