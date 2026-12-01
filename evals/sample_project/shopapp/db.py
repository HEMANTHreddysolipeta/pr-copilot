"""Data access with sqlite3. All queries are parameterised."""
from __future__ import annotations

import sqlite3


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, role TEXT, active INTEGER);
        CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY, name TEXT, price_cents INTEGER, stock INTEGER);
        CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, user_id INTEGER, total_cents INTEGER);
        """
    )
    return conn


def get_user(conn: sqlite3.Connection, username: str) -> dict | None:
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    return dict(row) if row else None


def search_products(conn: sqlite3.Connection, term: str, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT id, name, price_cents FROM products WHERE name LIKE ? ORDER BY name LIMIT ?",
        (f"%{term}%", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def reserve_stock(conn: sqlite3.Connection, product_id: int, qty: int) -> bool:
    """Atomically decrement stock; returns False if not enough stock."""
    cur = conn.execute(
        "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
        (qty, product_id, qty),
    )
    conn.commit()
    return cur.rowcount == 1


def orders_with_users(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT o.id, o.total_cents, u.username FROM orders o JOIN users u ON u.id = o.user_id ORDER BY o.id"
    ).fetchall()
    return [dict(r) for r in rows]
