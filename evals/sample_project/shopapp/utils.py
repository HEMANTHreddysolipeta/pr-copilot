"""Small shared helpers."""
from __future__ import annotations

import logging
import time
from typing import Callable, TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)


def retry(fn: Callable[[], T], attempts: int = 3, delay_s: float = 0.1) -> T:
    """Call fn, retrying on ConnectionError with linear backoff."""
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except ConnectionError as e:
            last = e
            log.warning("attempt %d/%d failed: %s", attempt, attempts, e)
            time.sleep(delay_s * attempt)
    assert last is not None
    raise last


def parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() in {"1", "true", "yes", "on"}


def safe_div(a: float, b: float, default: float = 0.0) -> float:
    return a / b if b else default


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    if not domain:
        return "***"
    return name[:1] + "***@" + domain
