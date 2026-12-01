"""FastAPI app: GitHub webhook receiver + the web dashboard (streaming chat with live tool
traces, review runner, approvals, metrics)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import threading
from importlib import resources
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from . import gitutil
from .actions import apply_local
from .chat import ChatSession
from .config import get_settings
from .github_handler import GitHubHandler
from .llm import LLMClient
from .review import Reviewer, render_markdown
from .safety import Sandbox
from .store import Store
from .tools import ToolContext

settings = get_settings()
store = Store(settings.db_path)
app = FastAPI(title="PR Copilot")
DEFAULT_REPO = Path(os.environ.get("PRC_REPO", ".")).resolve()


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret:
        return False
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _ctx(repo: str | None, base: str, head: str) -> ToolContext:
    root = Path(repo).resolve() if repo else DEFAULT_REPO
    if not (root / ".git").exists():
        raise HTTPException(400, f"{root} is not a git repository")
    work = gitutil.review_root(root, head, settings.data_dir)
    return ToolContext(repo_root=work, base=base, head=head, repo_name=root.name,
                       sandbox=Sandbox(settings.sandbox, settings.sandbox_image), store=store)


def _sse(run) -> StreamingResponse:
    """Run `run(emit)` in a thread and stream every event as Server-Sent Events."""
    q: queue.Queue = queue.Queue()

    def emit(event: dict) -> None:
        q.put(event)

    def worker() -> None:
        try:
            run(emit)
        except Exception as e:  # surface errors to the UI instead of hanging the stream
            q.put({"type": "error", "message": f"{type(e).__name__}: {e}"})
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()

    def gen():
        while True:
            ev = q.get()
            if ev is None:
                yield "event: end\ndata: {}\n\n"
                return
            yield f"data: {json.dumps(ev, default=str)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return resources.files("prcopilot").joinpath("web/index.html").read_text(encoding="utf-8")


@app.get("/api/status")
def status() -> dict:
    llm = LLMClient(settings.providers)
    branch = ""
    try:
        branch = gitutil.git(DEFAULT_REPO, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except Exception:
        pass
    return {"repo": str(DEFAULT_REPO), "branch": branch, "models": llm.describe(), "sandbox": settings.sandbox,
            "feedback": store.feedback_stats()}


class ChatReq(BaseModel):
    message: str
    repo: str | None = None
    base: str = "main"
    head: str = "HEAD"
    session: str = "web"


@app.post("/api/chat")
def chat(req: ChatReq):
    ctx = _ctx(req.repo, req.base, req.head)
    reviews = [r for r in store.list_reviews(20) if r["repo"] == ctx.repo_name]
    review_ctx = ""
    if reviews:
        r = reviews[0]
        review_ctx = r["summary"] + "\n" + "\n".join(f"- [{f['severity']}] {f['file']}:{f['line']} {f['title']}" for f in r["findings"])

    def run(emit):
        llm = LLMClient(settings.providers)
        session = ChatSession(llm, ctx, f"web:{ctx.repo_name}:{req.session}", review_context=review_ctx)
        res = session.ask(req.message, on_event=emit)
        emit({"type": "done", "usage": llm.usage.snapshot(), "pending_actions": res.pending_actions, "steps": res.steps})

    return _sse(run)


class ReviewReq(BaseModel):
    repo: str | None = None
    base: str = "main"
    head: str = "HEAD"
    mode: str = "full"
    title: str = ""


@app.post("/api/review")
def review(req: ReviewReq):
    ctx = _ctx(req.repo, req.base, req.head)

    def run(emit):
        llm = LLMClient(settings.providers)
        result = Reviewer(llm, ctx, mode=req.mode, parallel=settings.parallel, use_prompt_guard=settings.prompt_guard,
                          on_event=emit).review(req.title)
        store.save_review(ctx.repo_name, None, gitutil.head_sha(ctx.repo_root, req.head), req.mode,
                          [f.to_dict() for f in result.findings], result.metrics, result.summary)
        emit({"type": "result", "result": result.to_dict(), "markdown": render_markdown(result)})

    return _sse(run)


@app.get("/api/reviews")
def reviews() -> list[dict]:
    return store.list_reviews(30)


@app.get("/api/actions")
def actions() -> list[dict]:
    return store.list_actions()


@app.post("/api/actions/{action_id}/{verb}")
def decide(action_id: int, verb: str) -> dict:
    a = store.get_action(action_id)
    if not a:
        raise HTTPException(404, "no such action")
    if a["status"] != "pending":
        raise HTTPException(409, f"action already {a['status']}")
    if verb == "reject":
        store.decide_action(action_id, "rejected", decided_by="dashboard")
        return {"status": "rejected"}
    if verb != "approve":
        raise HTTPException(400, "verb must be approve or reject")
    try:
        res = apply_local(DEFAULT_REPO, a)
    except Exception as e:
        store.decide_action(action_id, "failed", str(e), decided_by="dashboard")
        raise HTTPException(409, str(e))
    store.decide_action(action_id, "applied", res, decided_by="dashboard")
    return {"status": "applied", **res}


class FeedbackReq(BaseModel):
    repo: str
    key: str
    vote: int
    note: str = ""


@app.post("/api/feedback")
def feedback(req: FeedbackReq) -> dict:
    store.add_feedback(req.repo, req.key, 1 if req.vote > 0 else -1, req.note)
    if req.vote < 0 and req.note.strip():
        store.add_rule(req.repo, req.note.strip(), source="feedback")
    return {"ok": True, "rules": store.rules(req.repo)}


@app.get("/api/rules/{repo}")
def rules(repo: str) -> list[str]:
    return store.rules(repo)


# ---------------------------------------------------------------------------
# GitHub webhook
# ---------------------------------------------------------------------------

def _workspace(full_name: str) -> Path:
    ws = settings.data_dir / "workspaces" / full_name.replace("/", "__")
    if not (ws / ".git").exists():
        ws.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://x-access-token:{settings.github_token}@github.com/{full_name}.git"
        gitutil.git(ws.parent, "clone", "--filter=blob:none", "--no-checkout", url, ws.name)
    return ws


def _handle_event(event: str, payload: dict) -> None:
    full_name = payload["repository"]["full_name"]
    handler = GitHubHandler(settings, full_name, _workspace(full_name), store=store)
    if event == "pull_request":
        handler.on_pull_request(payload)
    elif event == "issue_comment":
        handler.on_comment(payload)


@app.post("/webhook")
async def webhook(request: Request, background: BackgroundTasks) -> dict:
    body = await request.body()
    if not verify_signature(settings.webhook_secret, body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401, "invalid signature")
    event = request.headers.get("X-GitHub-Event", "")
    if event == "ping":
        return {"ok": True}
    if event not in {"pull_request", "issue_comment"}:
        return {"ignored": event}
    background.add_task(_handle_event, event, json.loads(body))
    return {"queued": event}
