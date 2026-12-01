"""Expose PR Copilot's tools (and the full review pipeline) as an MCP server, so any MCP
client (Claude Code, Cursor, VS Code, ...) can use them.

    prcopilot mcp --repo path/to/repo --base main
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from . import tools as T
from .config import get_settings
from .llm import LLMClient
from .review import Reviewer, render_markdown
from .safety import Sandbox
from .store import Store

server = MCPServer(
    name="pr-copilot",
    instructions="Code review tools for the configured git repository: search and read code, find references, "
                 "inspect the branch diff, run tests/linters/security scans in a sandbox, and run a full "
                 "multi-agent review of the current branch.",
)


def _ctx() -> T.ToolContext:
    s = get_settings()
    return T.ToolContext(repo_root=Path(os.environ.get("PRC_REPO", ".")).resolve(),
                         base=os.environ.get("PRC_BASE", "main"), head=os.environ.get("PRC_HEAD", "HEAD"),
                         repo_name=Path(os.environ.get("PRC_REPO", ".")).resolve().name,
                         sandbox=Sandbox(s.sandbox, s.sandbox_image), store=Store(s.db_path))


_CTX: T.ToolContext | None = None


def ctx() -> T.ToolContext:
    global _CTX
    if _CTX is None:
        _CTX = _ctx()
    return _CTX


def _safe(fn, *a, **kw) -> str:
    try:
        return fn(ctx(), *a, **kw)
    except T.ToolError as e:
        return f"ERROR: {e}"


@server.tool(description="Ranked code search (BM25 over functions/classes) for a natural-language or identifier query.")
def search_code(query: str, k: int = 5) -> str:
    return _safe(T.search_code, query, k)


@server.tool(description="Read a repository file with line numbers.")
def read_file(path: str, start_line: int = 1, end_line: int | None = None) -> str:
    return _safe(T.read_file, path, start_line, end_line)


@server.tool(description="Regex search across the repository.")
def grep_code(pattern: str, path: str = ".") -> str:
    return _safe(T.grep_code, pattern, path)


@server.tool(description="Definition and all usages of a symbol (AST-accurate for Python).")
def find_references(symbol: str) -> str:
    return _safe(T.find_references, symbol)


@server.tool(description="Diff of the current branch against the base branch, with line numbers.")
def get_diff(path: str | None = None) -> str:
    return _safe(T.get_diff, path)


@server.tool(description="Run pytest in the sandbox (optionally a single file or -k expression).")
def run_tests(target: str | None = None, keyword: str | None = None) -> str:
    return _safe(T.run_tests, target, keyword)


@server.tool(description="Run the bandit security scanner.")
def security_scan(path: str | None = None) -> str:
    return _safe(T.security_scan, path)


@server.tool(description="Run the ruff linter (errors, bugbear, security rules).")
def run_linter(path: str | None = None) -> str:
    return _safe(T.run_linter, path)


@server.tool(description="Audit requirements.txt dependencies against the OSV vulnerability database.")
def dependency_audit() -> str:
    return _safe(T.dependency_audit)


@server.tool(description="Run the full multi-agent review (triage, specialists, verifier) of the branch and return a Markdown report.")
def review_branch(mode: str = "full") -> str:
    s = get_settings()
    result = Reviewer(LLMClient(s.providers), ctx(), mode=mode, use_prompt_guard=s.prompt_guard).review()
    return render_markdown(result) + "\n\n```json\n" + json.dumps([f.to_dict() for f in result.findings], indent=1) + "\n```"


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
