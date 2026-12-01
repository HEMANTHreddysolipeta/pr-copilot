"""SQLite state: review history, chat threads, pending (approval-gated) actions, and
per-repo long-term memory learned from reviewer feedback."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT, pr INTEGER, head_sha TEXT, mode TEXT,
  findings TEXT, metrics TEXT, summary TEXT, created REAL
);
CREATE TABLE IF NOT EXISTS threads (
  key TEXT PRIMARY KEY, messages TEXT, updated REAL
);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  token TEXT, repo TEXT, pr INTEGER, tool TEXT, args TEXT, reason TEXT,
  status TEXT DEFAULT 'pending', result TEXT, created REAL, decided_by TEXT
);
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT, rule TEXT, source TEXT, created REAL
);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT, finding_key TEXT, vote INTEGER, note TEXT, created REAL
);
"""


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- reviews ----
    def save_review(self, repo: str, pr: int | None, head_sha: str, mode: str, findings: list[dict],
                    metrics: dict, summary: str) -> int:
        cur = self._exec(
            "INSERT INTO reviews(repo, pr, head_sha, mode, findings, metrics, summary, created) VALUES (?,?,?,?,?,?,?,?)",
            (repo, pr, head_sha, mode, json.dumps(findings), json.dumps(metrics), summary, time.time()),
        )
        return int(cur.lastrowid)

    def list_reviews(self, limit: int = 50) -> list[dict]:
        rows = self._all("SELECT * FROM reviews ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["findings"] = json.loads(r["findings"] or "[]")
            r["metrics"] = json.loads(r["metrics"] or "{}")
        return rows

    # ---- chat threads (short-term memory) ----
    def get_thread(self, key: str) -> list[dict]:
        rows = self._all("SELECT messages FROM threads WHERE key=?", (key,))
        return json.loads(rows[0]["messages"]) if rows else []

    def save_thread(self, key: str, messages: list[dict]) -> None:
        self._exec(
            "INSERT INTO threads(key, messages, updated) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET messages=excluded.messages, updated=excluded.updated",
            (key, json.dumps(messages), time.time()),
        )

    # ---- approval-gated actions ----
    def add_action(self, repo: str, pr: int | None, tool: str, args: dict, reason: str) -> dict:
        token = secrets.token_hex(3)
        cur = self._exec(
            "INSERT INTO actions(token, repo, pr, tool, args, reason, created) VALUES (?,?,?,?,?,?,?)",
            (token, repo, pr, tool, json.dumps(args), reason, time.time()),
        )
        return {"id": int(cur.lastrowid), "token": token}

    def get_action_by_token(self, token: str) -> dict | None:
        rows = self._all("SELECT id FROM actions WHERE token=?", (token.strip().lstrip("#"),))
        return self.get_action(rows[0]["id"]) if rows else None

    def import_action(self, action: dict) -> dict:
        """Re-create an action carried in a GitHub comment (stateless GitHub Actions mode)."""
        existing = self.get_action_by_token(action["token"])
        if existing:
            return existing
        self._exec(
            "INSERT INTO actions(token, repo, pr, tool, args, reason, created) VALUES (?,?,?,?,?,?,?)",
            (action["token"], action.get("repo", ""), action.get("pr"), action["tool"], json.dumps(action["args"]),
             action.get("reason", ""), time.time()),
        )
        return self.get_action_by_token(action["token"])

    def get_action(self, action_id: int) -> dict | None:
        rows = self._all("SELECT * FROM actions WHERE id=?", (action_id,))
        if not rows:
            return None
        row = rows[0]
        row["args"] = json.loads(row["args"])
        return row

    def list_actions(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self._all("SELECT * FROM actions WHERE status=? ORDER BY id DESC", (status,))
        else:
            rows = self._all("SELECT * FROM actions ORDER BY id DESC")
        for r in rows:
            r["args"] = json.loads(r["args"])
        return rows

    def decide_action(self, action_id: int, status: str, result: Any = None, decided_by: str = "") -> None:
        self._exec("UPDATE actions SET status=?, result=?, decided_by=? WHERE id=?",
                   (status, json.dumps(result) if result is not None else None, decided_by, action_id))

    # ---- long-term memory ----
    def add_rule(self, repo: str, rule: str, source: str = "feedback") -> int:
        existing = self._all("SELECT id FROM rules WHERE repo=? AND rule=?", (repo, rule))
        if existing:
            return int(existing[0]["id"])
        cur = self._exec("INSERT INTO rules(repo, rule, source, created) VALUES (?,?,?,?)", (repo, rule, source, time.time()))
        return int(cur.lastrowid)

    def rules(self, repo: str) -> list[str]:
        return [r["rule"] for r in self._all("SELECT rule FROM rules WHERE repo=? ORDER BY id", (repo,))]

    def add_feedback(self, repo: str, finding_key: str, vote: int, note: str = "") -> None:
        self._exec("INSERT INTO feedback(repo, finding_key, vote, note, created) VALUES (?,?,?,?,?)",
                   (repo, finding_key, vote, note, time.time()))

    def feedback_stats(self, repo: str | None = None) -> dict:
        if repo:
            rows = self._all("SELECT vote, COUNT(*) n FROM feedback WHERE repo=? GROUP BY vote", (repo,))
        else:
            rows = self._all("SELECT vote, COUNT(*) n FROM feedback GROUP BY vote")
        up = sum(r["n"] for r in rows if r["vote"] > 0)
        down = sum(r["n"] for r in rows if r["vote"] < 0)
        return {"up": up, "down": down, "helpful_rate": round(up / (up + down), 3) if up + down else None}
