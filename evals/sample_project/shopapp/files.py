"""Serving user uploads from a base directory."""
from __future__ import annotations

from pathlib import Path

ALLOWED_SUFFIXES = {".png", ".jpg", ".pdf"}
MAX_BYTES = 5 * 1024 * 1024


def safe_upload_path(base_dir: str, filename: str) -> Path:
    base = Path(base_dir).resolve()
    target = (base / filename).resolve()
    if base not in target.parents:
        raise PermissionError("path escapes upload directory")
    if target.suffix.lower() not in ALLOWED_SUFFIXES:
        raise ValueError("file type not allowed")
    return target


def read_upload(base_dir: str, filename: str) -> bytes:
    path = safe_upload_path(base_dir, filename)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("file too large")
    return path.read_bytes()
