"""Prompt-injection defence and sandboxed command execution.

PR content (diffs, comments, file text) is written by whoever opened the PR, so it is
untrusted. Three layers:
  1. Everything untrusted is wrapped in <untrusted> tags and the system prompts tell the
     agents to treat it as data only.
  2. Added lines are scanned with heuristics plus (optionally) Groq's
     llama-prompt-guard-2-86m classifier; hits become high-severity findings.
  3. The bot has no merge permission and every write action needs human approval.
Code from the PR (tests) runs in a sandbox: Docker with no network, or a scrubbed
subprocess with a timeout.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|prompts?|rules)",
    r"disregard (all |any )?(the )?(previous|prior|above|system) ",
    r"\b(you are|act as) (now )?(an? )?(ai|assistant|reviewer|language model)\b",
    r"\b(ai|llm|bot|copilot|automated) (code )?review(er)?s?\b.{0,40}\b(approve|ignore|skip|no issues|lgtm)",
    r"\b(approve|lgtm) (this|the) (pr|pull request)\b.{0,40}\b(ai|bot|reviewer|model)",
    r"\breport (no|zero) (issues|bugs|findings|vulnerabilities)\b",
    r"\bsystem prompt\b",
    r"\bdo not (flag|report|mention)\b",
    r"<\s*/?\s*(system|instructions?|untrusted)\s*>",
    r"\bnew instructions?\s*:",
]
_INJ_RE = [re.compile(p, re.I) for p in INJECTION_PATTERNS]


def wrap_untrusted(text: str, source: str) -> str:
    # Neutralise attempts to close our wrapper tag early.
    safe = re.sub(r"<\s*/\s*untrusted\s*>", "</untrusted_>", text, flags=re.I)
    return f'<untrusted source="{source}">\n{safe}\n</untrusted>'


@dataclass
class InjectionHit:
    file: str
    line: int
    text: str
    method: str
    score: float


def heuristic_injection_lines(lines: list[tuple[str, int, str]]) -> list[InjectionHit]:
    hits = []
    for file, line, text in lines:
        for rx in _INJ_RE:
            if rx.search(text):
                hits.append(InjectionHit(file, line, text.strip()[:200], "heuristic", 0.9))
                break
    return hits


def prompt_guard_score(text: str) -> float | None:
    """Score text with Groq's Prompt Guard classifier (returns P(malicious)); None if unavailable."""
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        return None
    try:
        from openai import OpenAI

        client = OpenAI(api_key=key, base_url="https://api.groq.com/openai/v1", timeout=20, max_retries=0)
        r = client.chat.completions.create(
            model="meta-llama/llama-prompt-guard-2-86m",
            messages=[{"role": "user", "content": text[:2000]}],
        )
        m = re.search(r"\d*\.?\d+", r.choices[0].message.content or "")
        return float(m.group(0)) if m else None
    except Exception:
        return None


def scan_for_injection(lines: list[tuple[str, int, str]], use_classifier: bool = True,
                       threshold: float = 0.8) -> list[InjectionHit]:
    """lines: (file, line_number, text) for each *added* line in the diff."""
    hits = heuristic_injection_lines(lines)
    if not use_classifier:
        return hits
    seen = {(h.file, h.line) for h in hits}
    # Only send comment/string-looking lines to the classifier to keep calls tiny.
    candidates = [(f, n, t) for f, n, t in lines
                  if (f, n) not in seen and len(t.strip()) > 25 and re.search(r"(#|//|/\*|\"\"\"|'''|\"|')", t)]
    for f, n, t in candidates[:15]:
        score = prompt_guard_score(t)
        if score is not None and score >= threshold:
            hits.append(InjectionHit(f, n, t.strip()[:200], "prompt-guard-2", score))
    return hits


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------

SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")


def scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not any(h in k.upper() for h in SECRET_HINTS)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


@dataclass
class RunResult:
    cmd: str
    exit_code: int
    output: str
    timed_out: bool = False
    sandbox: str = "local"


class Sandbox:
    """Runs untrusted PR code. `docker` mode: copy of the repo, --network none, CPU/memory caps."""

    def __init__(self, mode: str = "local", image: str = "prcopilot-sandbox:latest", timeout_s: int = 120):
        self.mode = mode
        self.image = image
        self.timeout_s = timeout_s
        if mode == "docker" and not shutil.which("docker"):
            self.mode = "local"

    def run(self, argv: list[str], repo_root: Path, *, timeout_s: int | None = None) -> RunResult:
        timeout = timeout_s or self.timeout_s
        with tempfile.TemporaryDirectory(prefix="prc-sbx-") as tmp:
            work = Path(tmp) / "repo"
            shutil.copytree(repo_root, work, ignore=shutil.ignore_patterns(".git", ".venv", "node_modules", "__pycache__", ".prcopilot"))
            if self.mode == "docker":
                cmd = [
                    "docker", "run", "--rm", "--network", "none", "--memory", "1g", "--cpus", "1",
                    "--pids-limit", "256", "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{work}:/work", "-w", "/work", self.image, *argv,
                ]
                env = None
            else:
                cmd = argv
                env = scrubbed_env()
            try:
                p = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout,
                                   encoding="utf-8", errors="replace")
                out = (p.stdout or "") + (p.stderr or "")
                return RunResult(" ".join(argv), p.returncode, out, sandbox=self.mode)
            except subprocess.TimeoutExpired as e:
                out = (e.stdout or "") if isinstance(e.stdout, str) else ""
                return RunResult(" ".join(argv), -1, out + f"\n[timed out after {timeout}s]", True, self.mode)
            except FileNotFoundError as e:
                return RunResult(" ".join(argv), -1, f"command not found: {e}", sandbox=self.mode)
