import pytest

from shopapp.auth import can_delete_users, can_manage_orders, hash_password, verify_password
from shopapp.cart import Cart
from shopapp.db import connect, get_user, reserve_stock, search_products
from shopapp.files import safe_upload_path
from shopapp.pagination import chunked, paginate
from shopapp.utils import mask_email, parse_bool, safe_div


def test_cart_total_with_coupon():
    c = Cart()
    c.add_item("a", 2, 500)
    c.add_item("b", 1, 1000)
    c.apply_coupon(10)
    assert c.total_cents() == 1800


def test_cart_rejects_bad_qty():
    with pytest.raises(ValueError):
        Cart().add_item("a", 0, 100)


def test_paginate():
    r = paginate(list(range(45)), 3, 20)
    assert r["items"] == list(range(40, 45))
    assert r["total_pages"] == 3
    assert r["has_next"] is False


def test_chunked():
    assert chunked([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_password_roundtrip():
    h = hash_password("s3cret!")
    assert verify_password("s3cret!", h)
    assert not verify_password("wrong", h)


def test_roles():
    assert can_manage_orders({"active": True, "role": "staff"})
    assert not can_delete_users({"active": True, "role": "staff"})
    assert not can_manage_orders({"active": False, "role": "admin"})


def test_db_queries():
    conn = connect()
    conn.execute("INSERT INTO users(username, role, active) VALUES ('ann', 'admin', 1)")
    conn.execute("INSERT INTO products(name, price_cents, stock) VALUES ('Blue mug', 900, 3)")
    assert get_user(conn, "ann")["role"] == "admin"
    assert search_products(conn, "mug")[0]["name"] == "Blue mug"
    assert reserve_stock(conn, 1, 2) is True
    assert reserve_stock(conn, 1, 2) is False


def test_upload_path(tmp_path):
    (tmp_path / "a.png").write_bytes(b"x")
    assert safe_upload_path(str(tmp_path), "a.png").name == "a.png"
    with pytest.raises(PermissionError):
        safe_upload_path(str(tmp_path), "../secret.png")


def test_utils():
    assert parse_bool("Yes") is True
    assert safe_div(1, 0) == 0.0
    assert mask_email("bob@example.com") == "b***@example.com"
