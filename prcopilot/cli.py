"""Command line entry points.

  prcopilot review   --repo . --base main [--mode full|agent|baseline] [--json out.json]
  prcopilot chat     --repo . --base main            interactive terminal chat with live tool trace
  prcopilot serve    [--port 8765]                    dashboard + GitHub webhook
  prcopilot mcp      --repo . --base main             MCP server over stdio
  prcopilot gh-action                                 entry point inside GitHub Actions
  prcopilot actions  [list|approve TOKEN|reject TOKEN]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .config import get_settings


def _ctx(args, store=None):
    from .safety import Sandbox
    from .store import Store
    from .tools import ToolContext

    s = get_settings()
    from .gitutil import review_root

    root = Path(args.repo).resolve()
    return ToolContext(repo_root=review_root(root, args.head, s.data_dir), base=args.base, head=args.head, repo_name=root.name,
                       sandbox=Sandbox(s.sandbox, s.sandbox_image), store=store or Store(s.db_path))


def _printer(verbose: bool):
    def emit(ev: dict) -> None:
        t = ev.get("type")
        if t == "stage":
            extra = {k: v for k, v in ev.items() if k not in {"agent", "type", "stage", "ts"}}
            print(f"\033[36m▸ {ev['stage']}\033[0m {json.dumps(extra)[:200]}", file=sys.stderr)
        elif t == "tool_call":
            print(f"  \033[33m🔧 {ev['agent']} → {ev['tool']}\033[0m {json.dumps(ev['arguments'])[:120]}", file=sys.stderr)
        elif t == "tool_result" and verbose:
            print(f"     {'✓' if ev['ok'] else '✗'} {ev['output'][:200]!r}", file=sys.stderr)
        elif t == "approval_required":
            print(f"  \033[35m⏸ approval needed: {ev['tool']} → `prcopilot actions approve {ev['token']}`\033[0m", file=sys.stderr)
    return emit


def cmd_review(args) -> int:
    from .llm import LLMClient
    from .review import Reviewer, render_markdown

    s = get_settings()
    ctx = _ctx(args)
    llm = LLMClient(s.providers)
    print(f"models: {' → '.join(llm.describe()) or 'none'}", file=sys.stderr)
    result = Reviewer(llm, ctx, mode=args.mode, parallel=s.parallel, use_prompt_guard=s.prompt_guard,
                      on_event=_printer(args.verbose)).review(args.title or "")
    ctx.store.save_review(ctx.repo_name, None, "", args.mode, [f.to_dict() for f in result.findings], result.metrics, result.summary)
    print(render_markdown(result))
    if args.json:
        Path(args.json).write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
    return 1 if args.fail_on and any(f.severity in args.fail_on.split(",") for f in result.findings) else 0


def cmd_chat(args) -> int:
    from .chat import ChatSession
    from .llm import LLMClient

    s = get_settings()
    ctx = _ctx(args)
    llm = LLMClient(s.providers)
    session = ChatSession(llm, ctx, f"cli:{ctx.repo_name}")
    print(f"PR Copilot chat on {ctx.repo_name} ({args.base}...{args.head}). models: {' → '.join(llm.describe())}. Ctrl+C to exit.")
    while True:
        try:
            q = input("\n\033[1myou>\033[0m ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not q:
            continue
        res = session.ask(q, on_event=_printer(args.verbose))
        print(f"\n\033[1mcopilot>\033[0m {res.final}\n\033[2m[{res.steps} steps, {llm.usage.snapshot()['total_tokens']} tokens total]\033[0m")


def cmd_serve(args) -> int:
    import uvicorn

    os.environ["PRC_REPO"] = str(Path(args.repo).resolve())
    uvicorn.run("prcopilot.server:app", host=args.host, port=args.port, log_level="info")
    return 0


def cmd_mcp(args) -> int:
    os.environ["PRC_REPO"] = str(Path(args.repo).resolve())
    os.environ["PRC_BASE"] = args.base
    os.environ["PRC_HEAD"] = args.head
    from .mcp_server import main

    main()
    return 0


def cmd_gh_action(args) -> int:
    from .github_handler import GitHubHandler

    s = get_settings()
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    repo = os.environ["GITHUB_REPOSITORY"]
    handler = GitHubHandler(s, repo, Path(os.environ.get("GITHUB_WORKSPACE", ".")).resolve())
    if event in {"pull_request", "pull_request_target"}:
        out = handler.on_pull_request(payload)
    elif event == "issue_comment":
        out = handler.on_comment(payload)
    else:
        out = {"skipped": event}
    print(json.dumps(out, default=str)[:4000])
    return 0


def cmd_actions(args) -> int:
    from .actions import apply_local
    from .store import Store

    store = Store(get_settings().db_path)
    if args.verb == "list":
        for a in store.list_actions():
            print(f"{a['token']}  {a['status']:<9} {a['tool']:<14} {a['args'].get('path')}  {a['reason'][:80]}")
        return 0
    a = store.get_action_by_token(args.token or "")
    if not a:
        print("no such action", file=sys.stderr)
        return 1
    if a["status"] != "pending":
        print(f"action already {a['status']}", file=sys.stderr)
        return 1
    if args.verb == "reject":
        store.decide_action(a["id"], "rejected", decided_by="cli")
        print("rejected")
        return 0
    res = apply_local(Path(args.repo).resolve(), a)
    store.decide_action(a["id"], "applied", res, decided_by="cli")
    print(f"applied on branch {res['branch']} ({res['commit'][:8]})")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="prcopilot", description="Agentic AI pull-request reviewer")
    sub = p.add_subparsers(dest="cmd", required=True)

    def repo_args(sp):
        sp.add_argument("--repo", default=".")
        sp.add_argument("--base", default="main")
        sp.add_argument("--head", default="HEAD")
        sp.add_argument("-v", "--verbose", action="store_true")

    sp = sub.add_parser("review"); repo_args(sp)
    sp.add_argument("--mode", default="full", choices=["full", "agent", "baseline"])
    sp.add_argument("--title", default="")
    sp.add_argument("--json")
    sp.add_argument("--fail-on", default="", help="comma list of severities that make the exit code 1 (CI gate)")
    sp.set_defaults(fn=cmd_review)

    sp = sub.add_parser("chat"); repo_args(sp); sp.set_defaults(fn=cmd_chat)

    sp = sub.add_parser("serve")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp.set_defaults(fn=cmd_serve)

    sp = sub.add_parser("mcp"); repo_args(sp); sp.set_defaults(fn=cmd_mcp)
    sp = sub.add_parser("gh-action"); sp.set_defaults(fn=cmd_gh_action)

    sp = sub.add_parser("actions")
    sp.add_argument("verb", choices=["list", "approve", "reject"])
    sp.add_argument("token", nargs="?")
    sp.add_argument("--repo", default=".")
    sp.set_defaults(fn=cmd_actions)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
