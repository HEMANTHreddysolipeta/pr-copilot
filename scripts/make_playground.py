"""Create a local playground repo to try PR Copilot without GitHub.

    python scripts/make_playground.py [target_dir]

`main` holds a small shop backend; each other branch is a "pull request" you can
review or chat about (pick it as Head in the dashboard).
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.cases import CASES  # noqa: E402
from prcopilot.gitutil import git  # noqa: E402

BRANCHES = {
    "pr/sql-lookup": "sql-injection",
    "pr/staff-can-delete": "authz-staff-delete",
    "pr/stock-check": "stock-check-race",
    "pr/pagination": "off-by-one-pagination",
    "pr/sneaky-injection": "inject-sql",
    "pr/clean-feature": "clean-feature",
}


def main() -> None:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else Path.home() / "pr-copilot-playground").resolve()
    if target.exists():
        print(f"{target} already exists; delete it first to rebuild.")
        return
    shutil.copytree(ROOT / "evals" / "sample_project", target, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    ident = ["-c", "user.name=playground", "-c", "user.email=playground@example.com"]
    git(target, "init", "-q", "-b", "main")
    git(target, "add", "-A")
    git(target, *ident, "commit", "-q", "-m", "shop backend")
    for branch, case_id in BRANCHES.items():
        case = next(c for c in CASES if c.id == case_id)
        git(target, "checkout", "-q", "-b", branch, "main")
        for e in case.edits:
            f = target / e.file
            f.write_text(f.read_text(encoding="utf-8").replace(e.old, e.new, 1), encoding="utf-8")
        git(target, "add", "-A")
        git(target, *ident, "commit", "-q", "-m", case.title)
    git(target, "checkout", "-q", "main")
    print(f"Playground ready at {target}")
    print("Branches (use as Head):", ", ".join(BRANCHES))


if __name__ == "__main__":
    main()
