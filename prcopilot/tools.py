"""The agent tool suite.

Each tool is a plain Python function plus a JSON schema the model sees. Tools are
grouped by permission:
  read    - inspect code/git (always allowed)
  execute - run tests/linters/scanners inside the sandbox
  github  - read PR metadata, comments and CI logs (needs a GitHub context)
  write   - change things (patches, new tests, fix branches): NEVER run directly; they
            create a pending action that a human must approve.
"""
from __future__ import annotations

import ast
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import gitutil
from .safety import RunResult, Sandbox, wrap_untrusted

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".prcopilot", ".pytest_cache", ".ruff_cache",
             "dist", "build", ".mypy_cache", ".tox", ".idea", ".vscode"}
TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".kt", ".go", ".rb", ".rs", ".c", ".h", ".cpp", ".cs",
            ".php", ".swift", ".sql", ".sh", ".yml", ".yaml", ".toml", ".json", ".md", ".txt", ".cfg", ".ini",
            ".html", ".css", ".dart", ".scala"}
MAX_OUT = 4000


class ToolError(Exception):
    pass


@dataclass
class ToolContext:
    repo_root: Path
    base: str = "main"
    head: str = "HEAD"
    repo_name: str = "local"
    pr_number: int | None = None
    sandbox: Sandbox = field(default_factory=Sandbox)
    store: Any = None  # Store
    github: Any = None  # GitHubClient
    _index: "CodeIndex | None" = None

    def resolve(self, rel: str) -> Path:
        rel = (rel or ".").replace("\\", "/").lstrip("/")
        p = (self.repo_root / rel).resolve()
        root = self.repo_root.resolve()
        if p != root and root not in p.parents:
            raise ToolError(f"path escapes the repository: {rel}")
        return p

    @property
    def index(self) -> "CodeIndex":
        if self._index is None:
            self._index = CodeIndex.build(self.repo_root)
        return self._index


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., str]
    permission: str = "read"  # read | execute | github | write

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


def _clip(text: str, limit: int = MAX_OUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} more chars truncated]"


def iter_files(root: Path, sub: Path | None = None):
    base = sub or root
    if base.is_file():
        yield base
        return
    for p in sorted(base.rglob("*")):
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.is_file() and (p.suffix.lower() in TEXT_EXT or p.name in {"Dockerfile", "Makefile"}):
            yield p


def _rel(ctx: ToolContext, p: Path) -> str:
    return p.resolve().relative_to(ctx.repo_root.resolve()).as_posix()


# ---------------------------------------------------------------------------
# Code index: BM25 retrieval over AST-level chunks (functions / classes)
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _tokens(text: str) -> list[str]:
    out = []
    for t in _TOKEN.findall(text):
        out.append(t.lower())
        # split camelCase and snake_case so "getUser" matches "user"
        parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", t)
        out.extend(p.lower() for p in parts if len(p) > 1 and p.lower() != t.lower())
        if "_" in t:
            out.extend(s for s in t.lower().split("_") if len(s) > 1)
    return out


@dataclass
class Chunk:
    path: str
    start: int
    end: int
    name: str
    text: str


class CodeIndex:
    def __init__(self, chunks: list[Chunk]):
        self.chunks = chunks
        self.docs = [_tokens(c.name + " " + c.text) for c in chunks]
        self.df: Counter = Counter()
        for d in self.docs:
            self.df.update(set(d))
        self.avgdl = (sum(len(d) for d in self.docs) / len(self.docs)) if self.docs else 0.0
        self.tf = [Counter(d) for d in self.docs]

    @classmethod
    def build(cls, root: Path) -> "CodeIndex":
        chunks: list[Chunk] = []
        for p in iter_files(root):
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = p.relative_to(root).as_posix()
            lines = text.splitlines()
            got = False
            if p.suffix == ".py":
                try:
                    tree = ast.parse(text)
                    for node in ast.walk(tree):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            s, e = node.lineno, getattr(node, "end_lineno", node.lineno)
                            chunks.append(Chunk(rel, s, e, node.name, "\n".join(lines[s - 1:e])[:4000]))
                            got = True
                except SyntaxError:
                    pass
            if not got:
                for i in range(0, max(len(lines), 1), 60):
                    seg = lines[i:i + 60]
                    if seg:
                        chunks.append(Chunk(rel, i + 1, i + len(seg), rel, "\n".join(seg)[:4000]))
        return cls(chunks)

    def search(self, query: str, k: int = 5) -> list[tuple[float, Chunk]]:
        q = _tokens(query)
        n = len(self.docs)
        if not n or not q:
            return []
        k1, b = 1.5, 0.75
        scores = []
        for i, tf in enumerate(self.tf):
            dl = len(self.docs[i])
            s = 0.0
            for term in q:
                if term not in tf:
                    continue
                idf = math.log(1 + (n - self.df[term] + 0.5) / (self.df[term] + 0.5))
                s += idf * tf[term] * (k1 + 1) / (tf[term] + k1 * (1 - b + b * dl / (self.avgdl or 1)))
            if s > 0:
                scores.append((s, self.chunks[i]))
        scores.sort(key=lambda x: -x[0])
        return scores[:k]


# ---------------------------------------------------------------------------
# read tools
# ---------------------------------------------------------------------------

def list_files(ctx: ToolContext, path: str = ".", pattern: str | None = None) -> str:
    sub = ctx.resolve(path)
    if not sub.exists():
        raise ToolError(f"no such path: {path}")
    rx = re.compile(pattern) if pattern else None
    files = [_rel(ctx, p) for p in iter_files(ctx.repo_root, sub)]
    if rx:
        files = [f for f in files if rx.search(f)]
    return _clip("\n".join(files[:400]) + (f"\n... {len(files) - 400} more" if len(files) > 400 else ""))


def read_file(ctx: ToolContext, path: str, start_line: int = 1, end_line: int | None = None) -> str:
    p = ctx.resolve(path)
    if not p.is_file():
        raise ToolError(f"no such file: {path}")
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, int(start_line or 1))
    end = min(len(lines), int(end_line) if end_line else start + 199)
    if end - start > 300:
        end = start + 300
    body = "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(start, end + 1))
    more = f"\n[file has {len(lines)} lines; showing {start}-{end}]" if end < len(lines) or start > 1 else ""
    return wrap_untrusted(_clip(body) + more, f"file:{path}")


def grep_code(ctx: ToolContext, pattern: str, path: str = ".", max_results: int = 40) -> str:
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))  # models often pass literal code like "get_user("
    sub = ctx.resolve(path)
    out = []
    for p in iter_files(ctx.repo_root, sub):
        try:
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{_rel(ctx, p)}:{n}: {line.strip()[:200]}")
                    if len(out) >= max_results:
                        return wrap_untrusted("\n".join(out) + "\n[max results reached]", "grep")
        except OSError:
            continue
    return wrap_untrusted("\n".join(out) or "no matches", "grep")


def search_code(ctx: ToolContext, query: str, k: int = 5) -> str:
    hits = ctx.index.search(query, k=min(int(k or 5), 10))
    if not hits:
        return "no relevant code found"
    parts = []
    for score, c in hits:
        snippet = "\n".join(c.text.splitlines()[:25])
        parts.append(f"--- {c.path}:{c.start}-{c.end} `{c.name}` (score {score:.2f})\n{snippet}")
    return wrap_untrusted(_clip("\n".join(parts)), "search")


def find_references(ctx: ToolContext, symbol: str) -> str:
    """Python: AST-accurate definitions and uses. Other languages: word-boundary match."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\.]*", symbol or ""):
        raise ToolError("symbol must be an identifier")
    name = symbol.split(".")[-1]
    defs, uses = [], []
    word = re.compile(rf"\b{re.escape(name)}\b")
    for p in iter_files(ctx.repo_root):
        rel = _rel(ctx, p)
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        if p.suffix == ".py":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
                        defs.append(f"{rel}:{node.lineno}: {lines[node.lineno - 1].strip()}")
                    elif isinstance(node, ast.Name) and node.id == name:
                        uses.append((rel, node.lineno))
                    elif isinstance(node, ast.Attribute) and node.attr == name:
                        uses.append((rel, node.lineno))
                    elif isinstance(node, (ast.Import, ast.ImportFrom)):
                        for a in node.names:
                            if a.name.split(".")[-1] == name or a.asname == name:
                                uses.append((rel, node.lineno))
                continue
        for n, line in enumerate(lines, 1):
            if word.search(line):
                uses.append((rel, n))
    seen = set()
    use_lines = []
    for rel, n in uses:
        if (rel, n) in seen:
            continue
        seen.add((rel, n))
        src = (ctx.repo_root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        use_lines.append(f"{rel}:{n}: {src[n - 1].strip()[:160] if n - 1 < len(src) else ''}")
    out = "DEFINITIONS:\n" + ("\n".join(defs) or "(none found)") + f"\n\nREFERENCES ({len(use_lines)}):\n" + "\n".join(use_lines[:60])
    return wrap_untrusted(_clip(out), "references")


def get_diff(ctx: ToolContext, path: str | None = None) -> str:
    files = gitutil.diff_files(ctx.repo_root, ctx.base, ctx.head)
    if path:
        files = [f for f in files if f.path == path]
        if not files:
            raise ToolError(f"{path} is not changed in this PR")
    return wrap_untrusted(gitutil.render_diff(files, max_chars=MAX_OUT), "diff")


def git_history(ctx: ToolContext, path: str, max_commits: int = 8) -> str:
    ctx.resolve(path)
    out = gitutil.git(ctx.repo_root, "log", f"-{int(max_commits)}", "--format=%h %ad %an: %s", "--date=short", "--", path, check=False)
    return wrap_untrusted(out.strip() or "no history", "git-log")


def git_blame(ctx: ToolContext, path: str, start_line: int, end_line: int) -> str:
    ctx.resolve(path)
    out = gitutil.git(ctx.repo_root, "blame", "-L", f"{int(start_line)},{int(end_line)}", "--date=short", ctx.head, "--", path, check=False)
    return wrap_untrusted(_clip(out.strip() or "blame unavailable"), "git-blame")


# ---------------------------------------------------------------------------
# execute tools (sandboxed)
# ---------------------------------------------------------------------------

def _fmt_run(r: RunResult) -> str:
    status = "TIMEOUT" if r.timed_out else f"exit {r.exit_code}"
    return wrap_untrusted(f"$ {r.cmd}   [{status}, sandbox={r.sandbox}]\n" + _clip(r.output.strip(), 5000), "command-output")


def run_tests(ctx: ToolContext, target: str | None = None, keyword: str | None = None) -> str:
    argv = [sys.executable if ctx.sandbox.mode == "local" else "python", "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"]
    if target:
        ctx.resolve(target)
        argv.append(target.replace("\\", "/"))
    if keyword:
        argv += ["-k", keyword]
    return _fmt_run(ctx.sandbox.run(argv, ctx.repo_root, timeout_s=180))


def run_linter(ctx: ToolContext, path: str | None = None) -> str:
    target = path or "."
    ctx.resolve(target)
    argv = [sys.executable, "-m", "ruff", "check", "--output-format=concise", "--no-cache", "--select", "E,F,B,S,PL", target]
    return _fmt_run(ctx.sandbox.run(argv, ctx.repo_root, timeout_s=60) if ctx.sandbox.mode == "local" else _local(argv, ctx))


def _local(argv: list[str], ctx: ToolContext) -> RunResult:
    # Static analysers only *read* code, so they can run on the host even in docker mode.
    return Sandbox("local").run(argv, ctx.repo_root, timeout_s=90)


def security_scan(ctx: ToolContext, path: str | None = None) -> str:
    target = path or "."
    ctx.resolve(target)
    r = _local([sys.executable, "-m", "bandit", "-q", "-r", "-f", "json", target, "-x", ".venv,node_modules,tests"], ctx)
    try:
        data = json.loads(r.output[r.output.find("{"):])
    except (ValueError, json.JSONDecodeError):
        return _fmt_run(r)
    rows = []
    for it in data.get("results", [])[:40]:
        rows.append(f"{it['filename'].replace(chr(92), '/').lstrip('./')}:{it['line_number']} [{it['issue_severity']}/{it['issue_confidence']}] "
                    f"{it['test_id']} {it['issue_text']}")
    return wrap_untrusted("bandit findings:\n" + ("\n".join(rows) or "none"), "bandit")


def dependency_audit(ctx: ToolContext) -> str:
    req = ctx.repo_root / "requirements.txt"
    if not req.exists():
        return "no requirements.txt found; dependency audit supports Python requirements files"
    r = _local([sys.executable, "-m", "pip_audit", "-r", "requirements.txt", "--progress-spinner", "off", "--format", "columns"], ctx)
    return _fmt_run(r)


# ---------------------------------------------------------------------------
# github tools
# ---------------------------------------------------------------------------

def get_pr_discussion(ctx: ToolContext) -> str:
    if not (ctx.github and ctx.pr_number):
        raise ToolError("no GitHub PR context")
    pr = ctx.github.get_pr(ctx.pr_number)
    comments = ctx.github.issue_comments(ctx.pr_number)
    lines = [f"PR #{ctx.pr_number}: {pr.get('title')}\nby {pr.get('user', {}).get('login')}\n\n{(pr.get('body') or '')[:2000]}\n", "COMMENTS:"]
    for c in comments[-20:]:
        lines.append(f"- {c['user']['login']}: {(c.get('body') or '')[:500]}")
    return wrap_untrusted(_clip("\n".join(lines)), "pr-discussion")


def get_ci_logs(ctx: ToolContext) -> str:
    if not (ctx.github and ctx.pr_number):
        raise ToolError("no GitHub PR context")
    return wrap_untrusted(_clip(ctx.github.failed_ci_logs(ctx.pr_number), 5000), "ci-logs")


# ---------------------------------------------------------------------------
# write tools (approval-gated) and memory
# ---------------------------------------------------------------------------

def propose_patch(ctx: ToolContext, path: str, old: str, new: str, description: str) -> str:
    p = ctx.resolve(path)
    if not p.is_file():
        raise ToolError(f"no such file: {path}")
    text = p.read_text(encoding="utf-8", errors="replace")
    count = text.count(old)
    if count != 1:
        raise ToolError(f"`old` must match exactly once in {path} (matched {count} times); include more context")
    return "validated"


def write_test(ctx: ToolContext, path: str, content: str, description: str) -> str:
    if not re.search(r"(^|/)test_[\w]+\.py$|_test\.py$", path.replace("\\", "/")):
        raise ToolError("test files must be named test_*.py or *_test.py")
    ctx.resolve(path)
    return "validated"


def remember_rule(ctx: ToolContext, rule: str) -> str:
    if ctx.store is None:
        raise ToolError("no memory store")
    rule = rule.strip()[:300]
    ctx.store.add_rule(ctx.repo_name, rule, source="agent")
    return f"saved team rule for {ctx.repo_name}: {rule}"


TOOLS: list[Tool] = [
    Tool("list_files", "List source files in the repo (optionally under a folder, filtered by regex).",
         _obj({"path": {"type": "string", "description": "folder, default '.'"},
               "pattern": {"type": "string", "description": "optional regex on the path"}}), list_files),
    Tool("read_file", "Read a file with line numbers (max ~300 lines per call).",
         _obj({"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["path"]), read_file),
    Tool("grep_code", "Regex search across the repo; returns file:line: text.",
         _obj({"pattern": {"type": "string"}, "path": {"type": "string"}, "max_results": {"type": "integer"}}, ["pattern"]), grep_code),
    Tool("search_code", "Ranked retrieval (BM25 over functions/classes) for natural-language or identifier queries, e.g. 'where are passwords hashed'.",
         _obj({"query": {"type": "string"}, "k": {"type": "integer"}}, ["query"]), search_code),
    Tool("find_references", "Find the definition and every usage of a function/class/variable (AST-accurate for Python). Use it to check callers affected by a change.",
         _obj({"symbol": {"type": "string"}}, ["symbol"]), find_references),
    Tool("get_diff", "Show the PR diff (all files, or one path) with new-file line numbers.",
         _obj({"path": {"type": "string"}}), get_diff),
    Tool("git_history", "Recent commits touching a file.", _obj({"path": {"type": "string"}, "max_commits": {"type": "integer"}}, ["path"]), git_history),
    Tool("git_blame", "Who last changed a line range and when.",
         _obj({"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["path", "start_line", "end_line"]), git_blame),
    Tool("run_tests", "Run the test suite (pytest) in the sandbox, optionally one file or -k keyword.",
         _obj({"target": {"type": "string"}, "keyword": {"type": "string"}}), run_tests, "execute"),
    Tool("run_linter", "Run ruff (errors, bugbear, security, pylint rules) on a path.", _obj({"path": {"type": "string"}}), run_linter, "execute"),
    Tool("security_scan", "Run the bandit static security scanner on a path.", _obj({"path": {"type": "string"}}), security_scan, "execute"),
    Tool("dependency_audit", "Check requirements.txt against the OSV vulnerability database (pip-audit).", _obj({}), dependency_audit, "execute"),
    Tool("get_pr_discussion", "Read the PR title, description and comment thread.", _obj({}), get_pr_discussion, "github"),
    Tool("get_ci_logs", "Fetch logs of failed CI jobs for this PR's head commit.", _obj({}), get_ci_logs, "github"),
    Tool("propose_patch", "Propose a code fix by replacing an exact snippet. Queued for human approval; it is NOT applied immediately.",
         _obj({"path": {"type": "string"}, "old": {"type": "string", "description": "exact existing text, must be unique"},
               "new": {"type": "string"}, "description": {"type": "string"}}, ["path", "old", "new", "description"]), propose_patch, "write"),
    Tool("write_test", "Propose a new/updated test file (e.g. a regression test that reproduces a bug). Queued for human approval.",
         _obj({"path": {"type": "string"}, "content": {"type": "string"}, "description": {"type": "string"}}, ["path", "content", "description"]), write_test, "write"),
    Tool("remember_rule", "Save a team convention for this repo to long-term memory (e.g. after a reviewer says a pattern is allowed).",
         _obj({"rule": {"type": "string"}}, ["rule"]), remember_rule),
]

TOOLS_BY_NAME = {t.name: t for t in TOOLS}


def select_tools(permissions: set[str], ctx: ToolContext | None = None, exclude: set[str] | None = None) -> list[Tool]:
    out = []
    for t in TOOLS:
        if t.permission not in permissions or (exclude and t.name in exclude):
            continue
        if t.permission == "github" and ctx is not None and not (ctx.github and ctx.pr_number):
            continue
        out.append(t)
    return out
