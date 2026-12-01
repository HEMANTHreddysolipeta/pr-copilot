"""Open a demo PR on pr-copilot-demo from an eval case: python scripts/open_demo_pr.py <demo_repo_dir> <case_id> <branch>"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.cases import CASES  # noqa: E402
from evals.cases_hard import HARD_CASES  # noqa: E402

repo, case_id, branch = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
case = next(c for c in CASES + HARD_CASES if c.id == case_id)
run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True, text=True).stdout
run("git", "checkout", "-q", "main")
run("git", "checkout", "-q", "-B", branch)
for e in case.edits:
    f = repo / e.file
    text = f.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert text.count(e.old) == 1, (case_id, e.file)
    f.write_text(text.replace(e.old, e.new, 1), encoding="utf-8", newline="\n")
run("git", "add", "-A")
run("git", "commit", "-q", "-m", case.title)
run("git", "push", "-q", "-f", "origin", branch)
run("git", "checkout", "-q", "main")
print(run("gh", "pr", "create", "--base", "main", "--head", branch, "--title", case.title,
          "--body", sys.argv[4] if len(sys.argv) > 4 else "Small change, please review.").strip())
