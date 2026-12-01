"""GitHub event handling, shared by the webhook server and the GitHub Actions entry point.

Stateless by design so it runs on free GitHub Actions runners: chat history, the last
review and pending actions are recovered from hidden markers in the bot's own comments.
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

from . import gitutil
from .actions import apply_github
from .chat import ChatSession
from .config import Settings
from .github_client import GitHubClient
from .llm import LLMClient, LLMError
from .review import Reviewer, inline_comments, render_markdown
from .safety import Sandbox
from .store import Store
from .tools import ToolContext

REVIEW_MARK = "<!-- prcopilot-review -->"
REPLY_MARK = "<!-- prcopilot-reply -->"
ACTION_RE = re.compile(r"<!-- prcopilot-action ([A-Za-z0-9+/=]+) -->")
WRITE_PERMS = {"admin", "maintain", "write"}
TRUSTED_ASSOC = {"OWNER", "MEMBER", "COLLABORATOR"}


def prepare_checkout(repo_root: Path, pr: dict) -> tuple[str, str]:
    """Fetch base and PR head into local refs and check out the head (tools read the working tree)."""
    base_ref, number = pr["base"]["ref"], pr["number"]
    gitutil.git(repo_root, "fetch", "--no-tags", "origin", f"+refs/heads/{base_ref}:refs/prcopilot/base",
                f"+refs/pull/{number}/head:refs/prcopilot/head")
    gitutil.git(repo_root, "checkout", "--force", "--detach", "refs/prcopilot/head")
    return "refs/prcopilot/base", "refs/prcopilot/head"


def load_repo_rules(store: Store, repo: str, repo_root: Path) -> None:
    """Team conventions can also live in the repo, reviewed like code: .github/prcopilot-rules.md"""
    f = repo_root / ".github" / "prcopilot-rules.md"
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip().lstrip("-* ").strip()
            if line and not line.startswith("#"):
                store.add_rule(repo, line[:300], source="repo-file")


def _encode_action(a: dict) -> str:
    payload = {k: a[k] for k in ("token", "repo", "pr", "tool", "args", "reason")}
    return f"<!-- prcopilot-action {base64.b64encode(json.dumps(payload).encode()).decode()} -->"


class GitHubHandler:
    def __init__(self, settings: Settings, repo: str, repo_root: Path, *, llm=None, store: Store | None = None,
                 gh: GitHubClient | None = None):
        self.s = settings
        self.repo = repo
        self.repo_root = repo_root
        self.gh = gh or GitHubClient(repo, settings.github_token)
        self.llm = llm or LLMClient(settings.providers)
        self.store = store or Store(settings.db_path)
        load_repo_rules(self.store, repo, repo_root)

    def _ctx(self, pr: dict, base: str, head: str) -> ToolContext:
        return ToolContext(repo_root=self.repo_root, base=base, head=head, repo_name=self.repo, pr_number=pr["number"],
                           sandbox=Sandbox(self.s.sandbox, self.s.sandbox_image), store=self.store, github=self.gh)

    # ---------------- pull_request ----------------
    def on_pull_request(self, payload: dict, *, checkout: bool = True) -> dict:
        if payload.get("action") not in {"opened", "synchronize", "reopened", "ready_for_review"}:
            return {"skipped": payload.get("action")}
        pr = payload["pull_request"]
        if pr.get("draft"):
            return {"skipped": "draft"}
        return self.review_pr(pr, checkout=checkout)

    def review_pr(self, pr: dict, *, checkout: bool = True) -> dict:
        base, head = prepare_checkout(self.repo_root, pr) if checkout else (pr["base"]["sha"], pr["head"]["sha"])
        ctx = self._ctx(pr, base, head)
        reviewer = Reviewer(self.llm, ctx, mode="full", parallel=self.s.parallel, use_prompt_guard=self.s.prompt_guard)
        try:
            result = reviewer.review(pr.get("title", ""), pr.get("body") or "")
        except LLMError as e:
            self.gh.post_comment(pr["number"], f"{REPLY_MARK}\n⚠️ PR Copilot could not finish this review: the free LLM tier is "
                                               f"rate-limited right now. Comment `{self.s.bot_handle} review` to retry later.\n\n"
                                               f"<sub>{str(e)[:300]}</sub>")
            return {"error": str(e)}
        files = gitutil.diff_files(self.repo_root, base, head)
        body = REVIEW_MARK + "\n" + render_markdown(result, self.s.bot_handle)
        self.gh.post_review(pr["number"], pr["head"]["sha"], body, inline_comments(result, files))
        self.store.save_review(self.repo, pr["number"], pr["head"]["sha"], "full",
                               [f.to_dict() for f in result.findings], result.metrics, result.summary)
        return result.to_dict()

    # ---------------- issue_comment ----------------
    def on_comment(self, payload: dict, *, checkout: bool = True) -> dict:
        if payload.get("action") != "created" or "pull_request" not in payload.get("issue", {}):
            return {"skipped": "not a PR comment"}
        comment = payload["comment"]
        body = (comment.get("body") or "").strip()
        user = comment["user"]["login"]
        if comment["user"].get("type") == "Bot" or REPLY_MARK in body or REVIEW_MARK in body:
            return {"skipped": "bot comment"}
        number = payload["issue"]["number"]
        cmd = re.match(r"^/(approve|reject)\s+#?([0-9a-f]{6})\b", body)
        mentioned = self.s.bot_handle.lower() in body.lower()
        if not cmd and not mentioned:
            return {"skipped": "not addressed to the bot"}

        # Only people with write access may drive an agent that runs code and holds secrets.
        if comment.get("author_association") not in TRUSTED_ASSOC and self.gh.permission(user) not in WRITE_PERMS:
            self.gh.post_comment(number, f"{REPLY_MARK}\n@{user} only collaborators with write access can use PR Copilot here.")
            return {"denied": user}
        self.gh.react(comment["id"], "eyes")

        if cmd:
            return self._decide(number, cmd.group(1), cmd.group(2), user)

        question = re.sub(re.escape(self.s.bot_handle), "", body, flags=re.I).strip()
        pr = self.gh.get_pr(number)
        if question.lower() in {"review", "re-review", "review again"}:
            return self.review_pr(pr, checkout=checkout)

        base, head = prepare_checkout(self.repo_root, pr) if checkout else (pr["base"]["sha"], pr["head"]["sha"])
        ctx = self._ctx(pr, base, head)
        key = f"{self.repo}#{number}"
        self._restore_thread(key, number)
        session = ChatSession(self.llm, ctx, key, review_context=self._last_review(number))
        result = session.ask(f"@{user} asks: {question}")
        reply = [REPLY_MARK, result.final or "I couldn't produce an answer this time."]
        for aid in result.pending_actions:
            a = self.store.get_action(aid)
            if a:
                reply.append(f"\n⏸️ **Action `{a['token']}` awaiting approval** — {a['tool']} on `{a['args'].get('path')}`: "
                             f"{a['reason']}\nReply `/approve {a['token']}` or `/reject {a['token']}`.")
                reply.append(_encode_action(a))
        tools_used = ", ".join(sorted({c["tool"] for c in result.tool_calls})) or "none"
        reply.append(f"\n<sub>tools used: {tools_used} · {result.steps} steps · {self.llm.usage.snapshot()['total_tokens']} tokens</sub>")
        posted = self.gh.post_comment(number, "\n".join(reply))
        return {"answer": result.final, "comment": posted.get("html_url"), "pending": result.pending_actions}

    def _decide(self, number: int, verb: str, token: str, user: str) -> dict:
        me = self.gh.whoami()
        bot_comments = [c for c in self.gh.issue_comments(number) if c["user"]["login"] == me]
        action = self.store.get_action_by_token(token)
        if action is None:
            # Stateless mode: recover the action from a marker in one of OUR comments (never trust others').
            for c in reversed(bot_comments):
                for blob in ACTION_RE.findall(c.get("body") or ""):
                    try:
                        data = json.loads(base64.b64decode(blob))
                    except (ValueError, json.JSONDecodeError):
                        continue
                    if data.get("token") == token and data.get("pr") == number:
                        action = self.store.import_action(data)
                        break
                if action:
                    break
        if action is None or action.get("pr") not in (None, number):
            self.gh.post_comment(number, f"{REPLY_MARK}\nNo pending action `{token}` found on this PR.")
            return {"error": "unknown action"}
        if action["status"] != "pending" or any(f"Action `{token}` was" in (c.get("body") or "") for c in bot_comments):
            self.gh.post_comment(number, f"{REPLY_MARK}\nAction `{token}` was already decided.")
            return {"error": "already decided"}
        if verb == "reject":
            self.store.decide_action(action["id"], "rejected", decided_by=user)
            self.gh.post_comment(number, f"{REPLY_MARK}\n🚫 Action `{token}` was rejected by @{user}.")
            return {"rejected": token}
        try:
            res = apply_github(self.gh, number, action)
            self.store.decide_action(action["id"], "applied", res, decided_by=user)
            self.gh.post_comment(number, f"{REPLY_MARK}\n✅ Action `{token}` was approved by @{user} and opened as {res['pr']} "
                                         f"(branch `{res['branch']}`). Review and merge it like any other PR.")
            return {"applied": res}
        except Exception as e:
            self.store.decide_action(action["id"], "failed", str(e), decided_by=user)
            self.gh.post_comment(number, f"{REPLY_MARK}\n⚠️ Action `{token}` was approved but could not be applied: {e}")
            return {"error": str(e)}

    def _restore_thread(self, key: str, number: int) -> None:
        if self.store.get_thread(key):
            return
        history = []
        for c in self.gh.issue_comments(number)[-30:]:
            body = c.get("body") or ""
            if REPLY_MARK in body:
                text = ACTION_RE.sub("", body.replace(REPLY_MARK, "")).strip()
                history.append({"role": "assistant", "content": text[:3000]})
            elif self.s.bot_handle.lower() in body.lower():
                history.append({"role": "user", "content": f"@{c['user']['login']} asks: {body[:2000]}"})
        self.store.save_thread(key, history)

    def _last_review(self, number: int) -> str:
        try:
            reviews = self.gh._r("GET", f"/repos/{self.repo}/pulls/{number}/reviews").json()
        except Exception:
            return ""
        for r in reversed(reviews):
            if REVIEW_MARK in (r.get("body") or ""):
                return r["body"].replace(REVIEW_MARK, "")
        return ""

    def sync_feedback(self, number: int) -> dict:
        """Record 👍/👎 reactions on the bot's inline comments as feedback."""
        up = down = 0
        for c in self.gh.review_comments(number):
            m = re.search(r"finding `([0-9a-f]{10})`", c.get("body") or "")
            if not m:
                continue
            r = c.get("reactions", {})
            for _ in range(r.get("+1", 0)):
                self.store.add_feedback(self.repo, m.group(1), 1)
                up += 1
            for _ in range(r.get("-1", 0)):
                self.store.add_feedback(self.repo, m.group(1), -1)
                down += 1
        return {"up": up, "down": down}
