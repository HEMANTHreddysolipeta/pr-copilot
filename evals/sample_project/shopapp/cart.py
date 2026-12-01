"""Shopping cart with prices kept in integer cents."""
from __future__ import annotations

from dataclasses import dataclass, field

MAX_QTY = 100


@dataclass
class LineItem:
    sku: str
    qty: int
    unit_cents: int

    @property
    def subtotal(self) -> int:
        return self.qty * self.unit_cents


@dataclass
class Cart:
    items: dict[str, LineItem] = field(default_factory=dict)
    coupon_pct: int = 0

    def add_item(self, sku: str, qty: int, unit_cents: int) -> None:
        if qty <= 0:
            raise ValueError("quantity must be positive")
        if unit_cents < 0:
            raise ValueError("price cannot be negative")
        current = self.items.get(sku)
        new_qty = qty + (current.qty if current else 0)
        if new_qty > MAX_QTY:
            raise ValueError(f"at most {MAX_QTY} units per item")
        self.items[sku] = LineItem(sku, new_qty, unit_cents)

    def remove_item(self, sku: str, qty: int | None = None) -> None:
        item = self.items.get(sku)
        if item is None:
            return
        if qty is None or qty >= item.qty:
            del self.items[sku]
        else:
            item.qty -= qty

    def apply_coupon(self, pct: int) -> None:
        if not 0 <= pct <= 50:
            raise ValueError("coupon must be between 0 and 50 percent")
        self.coupon_pct = pct

    def total_cents(self) -> int:
        gross = sum(i.subtotal for i in self.items.values())
        discount = gross * self.coupon_pct // 100
        return gross - discount

    def item_count(self) -> int:
        return sum(i.qty for i in self.items.values())
