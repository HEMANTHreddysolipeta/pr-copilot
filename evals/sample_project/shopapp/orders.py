"""Order placement: validates the request, reserves stock and records the order."""
from __future__ import annotations

import logging
import sqlite3

from .auth import can_manage_orders
from .cart import Cart
from .db import reserve_stock
from .utils import mask_email

log = logging.getLogger(__name__)


def place_order(conn: sqlite3.Connection, user: dict, cart: Cart, product_ids: dict[str, int]) -> int:
    if not user.get("active"):
        raise PermissionError("inactive account")
    if not cart.items:
        raise ValueError("cart is empty")
    for sku, item in cart.items.items():
        if sku not in product_ids:
            raise KeyError(f"unknown sku {sku}")
        if not reserve_stock(conn, product_ids[sku], item.qty):
            raise RuntimeError(f"out of stock: {sku}")
    cur = conn.execute("INSERT INTO orders(user_id, total_cents) VALUES (?, ?)", (user["id"], cart.total_cents()))
    conn.commit()
    log.info("order %s placed by %s", cur.lastrowid, mask_email(user.get("email", "")))
    return int(cur.lastrowid)


def refund_order(conn: sqlite3.Connection, actor: dict, order_id: int) -> None:
    if not can_manage_orders(actor):
        raise PermissionError("not allowed to refund")
    conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
    conn.commit()
