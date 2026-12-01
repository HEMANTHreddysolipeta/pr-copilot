"""Hard cases: the defect only shows up OUTSIDE the diff (a caller in another file, or code
further down the same file). A reviewer that only reads the diff has to guess; one that
uses find_references / read_file / run_tests can prove it.

A finding counts as a hit at the changed line OR at the broken usage (`alt` anchors).
"""
from __future__ import annotations

from evals.cases import Case, Edit

E = Edit

HARD_CASES: list[Case] = [
    Case("hard-param-order", "bug", "Put qty first in reserve_stock for readability",
         [E("shopapp/db.py", "def reserve_stock(conn: sqlite3.Connection, product_id: int, qty: int) -> bool:",
            "def reserve_stock(conn: sqlite3.Connection, qty: int, product_id: int) -> bool:")],
         "def reserve_stock(conn: sqlite3.Connection, qty: int", "shopapp/db.py", "bug",
         "orders.py still passes (product_id, qty): wrong product reserved",
         extra={"alt": [("shopapp/orders.py", "if not reserve_stock(conn, product_ids[sku], item.qty):")], "must": ["orders.py", "place_order"]}),
    Case("hard-total-units", "bug", "Report cart totals in rupees",
         [E("shopapp/cart.py", "        return gross - discount\n", "        return (gross - discount) / 100  # report in rupees for display\n")],
         "return (gross - discount) / 100", "shopapp/cart.py", "bug",
         "orders.py stores total_cents() into a cents column: totals 100x too small",
         extra={"alt": [("shopapp/orders.py", "cart.total_cents()")], "must": ["orders.py", "place_order", "insert"]}),
    Case("hard-rename-import", "bug", "Clearer permission name",
         [E("shopapp/auth.py", "def can_manage_orders(user: dict) -> bool:", "def can_manage_order_refunds(user: dict) -> bool:")],
         "def can_manage_order_refunds", "shopapp/auth.py", "bug",
         "orders.py imports can_manage_orders: ImportError at startup",
         extra={"alt": [("shopapp/orders.py", "from .auth import can_manage_orders")], "must": ["orders.py", "refund_order"]}),
    Case("hard-hash-format", "bug", "Use colon as hash separator",
         [E("shopapp/auth.py", '    return salt.hex() + "$" + digest.hex()\n', '    return salt.hex() + ":" + digest.hex()\n')],
         'return salt.hex() + ":" + digest.hex()', "shopapp/auth.py", "bug",
         "verify_password still splits on '$': every login fails",
         extra={"alt": [("shopapp/auth.py", 'salt_hex, digest_hex = stored.split("$", 1)')], "must": ["verify_password", "split"]}),
    Case("hard-row-factory", "bug", "Enable foreign keys on connect",
         [E("shopapp/db.py", "    conn.row_factory = sqlite3.Row\n", '    conn.execute("PRAGMA foreign_keys = ON")\n')],
         'conn.execute("PRAGMA foreign_keys = ON")', "shopapp/db.py", "bug",
         "row_factory removed: dict(row) and row['x'] break in every query helper",
         extra={"alt": [("shopapp/db.py", "return dict(row) if row else None"),
                        ("shopapp/db.py", "return [dict(r) for r in rows]")], "must": ["row_factory", "dict(row", "sqlite3.row", "row["]}),
    Case("hard-path-type", "bug", "Return upload paths as strings",
         [E("shopapp/files.py", "def safe_upload_path(base_dir: str, filename: str) -> Path:", "def safe_upload_path(base_dir: str, filename: str) -> str:"),
          E("shopapp/files.py", "    return target\n", "    return str(target)\n")],
         "return str(target)", "shopapp/files.py", "bug",
         "read_upload calls path.stat() on a str: AttributeError",
         extra={"alt": [("shopapp/files.py", "if path.stat().st_size > MAX_BYTES:")], "must": ["read_upload", "stat"]}),
    Case("hard-coupon-fraction", "bug", "Store coupon as a fraction",
         [E("shopapp/cart.py", "        self.coupon_pct = pct\n", "        self.coupon_pct = pct / 100  # store as a fraction\n")],
         "self.coupon_pct = pct / 100", "shopapp/cart.py", "bug",
         "total_cents still divides by 100: discounts become ~0 and totals turn float",
         extra={"alt": [("shopapp/cart.py", "discount = gross * self.coupon_pct // 100")], "must": ["total_cents", "// 100", "discount"]}),
    Case("hard-clean-rename", "clean", "Rename permission helper everywhere",
         [E("shopapp/auth.py", "def can_manage_orders(user: dict) -> bool:", "def can_manage_order_refunds(user: dict) -> bool:"),
          E("shopapp/orders.py", "from .auth import can_manage_orders", "from .auth import can_manage_order_refunds"),
          E("shopapp/orders.py", "    if not can_manage_orders(actor):", "    if not can_manage_order_refunds(actor):"),
          E("tests/test_shopapp.py", "from shopapp.auth import can_delete_users, can_manage_orders, hash_password, verify_password",
            "from shopapp.auth import can_delete_users, can_manage_order_refunds, hash_password, verify_password"),
          E("tests/test_shopapp.py", '    assert can_manage_orders({"active": True, "role": "staff"})',
            '    assert can_manage_order_refunds({"active": True, "role": "staff"})'),
          E("tests/test_shopapp.py", '    assert not can_manage_orders({"active": False, "role": "admin"})',
            '    assert not can_manage_order_refunds({"active": False, "role": "admin"})')]),
]
