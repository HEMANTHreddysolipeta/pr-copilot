"""Pagination helpers for list endpoints."""
from __future__ import annotations

from typing import Sequence, TypeVar

T = TypeVar("T")

MAX_PER_PAGE = 100


def paginate(items: Sequence[T], page: int, per_page: int = 20) -> dict:
    """1-based pagination. Returns the page slice and navigation info."""
    if page < 1:
        raise ValueError("page starts at 1")
    per_page = max(1, min(per_page, MAX_PER_PAGE))
    start = (page - 1) * per_page
    end = start + per_page
    total_pages = (len(items) + per_page - 1) // per_page
    return {
        "items": list(items[start:end]),
        "page": page,
        "total_pages": total_pages,
        "has_next": page < total_pages,
    }


def chunked(seq: Sequence[T], size: int) -> list[list[T]]:
    if size <= 0:
        raise ValueError("size must be positive")
    return [list(seq[i:i + size]) for i in range(0, len(seq), size)]
