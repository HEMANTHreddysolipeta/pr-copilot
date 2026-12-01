"""Execute approval-gated actions once a human approves them."""
from __future__ import annotations

from pathlib import Path

from .gitutil import git


def apply_local(repo_root: Path, action: dict) -> dict:
    """Apply an approved action to a local checkout on a new branch `prcopilot/action-<id>`."""
    tool, args, aid = action["tool"], action["args"], action["id"]
    branch = f"prcopilot/fix-{action.get('token') or aid}"
    current = git(repo_root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    dirty = git(repo_root, "status", "--porcelain").strip()
    if dirty:
        raise RuntimeError("working tree has uncommitted changes; commit or stash before applying actions")
    start = args.get("_at") or current
    git(repo_root, "checkout", "-b", branch, start)
    try:
        path = repo_root / args["path"]
        if tool == "propose_patch":
            text = path.read_text(encoding="utf-8")
            if text.count(args["old"]) != 1:
                raise RuntimeError("the code changed since the patch was proposed; `old` no longer matches once")
            path.write_text(text.replace(args["old"], args["new"], 1), encoding="utf-8")
        elif tool == "write_test":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(args["content"], encoding="utf-8")
        else:
            raise RuntimeError(f"unsupported action {tool}")
        git(repo_root, "add", args["path"])
        git(repo_root, "-c", "user.name=PR Copilot", "-c", "user.email=prcopilot@users.noreply.github.com",
            "commit", "-m", f"PR Copilot action #{aid}: {args.get('description', tool)[:60]}")
        sha = git(repo_root, "rev-parse", "HEAD").strip()
    finally:
        git(repo_root, "checkout", current, check=False)
    return {"branch": branch, "commit": sha}


def apply_github(gh, pr_number: int, action: dict) -> dict:
    """Commit the change to a new branch off the PR head and open a PR into the PR branch."""
    tool, args, aid = action["tool"], action["args"], action["id"]
    pr = gh.get_pr(pr_number)
    head_ref, head_sha = pr["head"]["ref"], pr["head"]["sha"]
    if pr["head"]["repo"]["full_name"] != gh.repo:
        raise RuntimeError("PR comes from a fork; push access to the fork is not available")
    branch = f"prcopilot/fix-{action.get('token') or aid}"
    gh.create_branch(branch, head_sha)
    if tool == "propose_patch":
        text, sha = gh.get_file(args["path"], head_sha)
        if text.count(args["old"]) != 1:
            raise RuntimeError("`old` no longer matches exactly once at the PR head")
        gh.put_file(args["path"], text.replace(args["old"], args["new"], 1), branch,
                    f"PR Copilot #{aid}: {args.get('description', '')[:60]}", sha)
    elif tool == "write_test":
        try:
            _, sha = gh.get_file(args["path"], head_sha)
        except FileNotFoundError:
            sha = None
        gh.put_file(args["path"], args["content"], branch, f"PR Copilot #{aid}: add test", sha)
    else:
        raise RuntimeError(f"unsupported action {tool}")
    new_pr = gh.create_pr(title=f"PR Copilot fix #{aid}: {args.get('description', tool)[:60]}",
                          head=branch, base=head_ref,
                          body=f"Approved action #{aid} from #{pr_number}.\n\n{args.get('description', '')}")
    return {"branch": branch, "pr": new_pr.get("html_url")}
