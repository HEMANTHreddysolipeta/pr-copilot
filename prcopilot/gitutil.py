"""Git helpers: diffs, changed files, and mapping diff lines for inline PR comments."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()[:500]}")
    return p.stdout


def merge_base(repo: Path, base: str, head: str) -> str:
    try:
        return git(repo, "merge-base", base, head).strip()
    except RuntimeError:
        return base


def head_sha(repo: Path, ref: str = "HEAD") -> str:
    return git(repo, "rev-parse", ref).strip()


@dataclass
class FileDiff:
    path: str
    status: str  # added | modified | deleted | renamed
    patch: str
    added_lines: list[tuple[int, str]] = field(default_factory=list)  # (new line number, text)
    commentable: set[int] = field(default_factory=set)  # new-side lines GitHub accepts inline comments on

    @property
    def additions(self) -> int:
        return len(self.added_lines)


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_patch(path: str, patch: str, status: str = "modified") -> FileDiff:
    fd = FileDiff(path=path, status=status, patch=patch)
    new_line = 0
    for line in patch.splitlines():
        m = _HUNK.match(line)
        if m:
            new_line = int(m.group(3))
            continue
        if line.startswith(("diff --git", "index ", "--- ", "+++ ", "new file", "deleted file", "similarity", "rename ")):
            continue
        if line.startswith("+"):
            fd.added_lines.append((new_line, line[1:]))
            fd.commentable.add(new_line)
            new_line += 1
        elif line.startswith("-"):
            continue
        elif line.startswith("\\"):
            continue
        else:
            fd.commentable.add(new_line)
            new_line += 1
    return fd


def diff_files(repo: Path, base: str, head: str = "HEAD", context: int = 3) -> list[FileDiff]:
    mb = merge_base(repo, base, head)
    names = git(repo, "diff", "--name-status", "-M", mb, head).strip().splitlines()
    out: list[FileDiff] = []
    for row in names:
        parts = row.split("\t")
        code = parts[0][0]
        path = parts[-1]
        status = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}.get(code, "modified")
        patch = git(repo, "diff", f"-U{context}", "-M", mb, head, "--", path)
        out.append(parse_patch(path, patch, status))
    return out


def render_diff(files: list[FileDiff], max_chars: int = 14000) -> str:
    """Diff text with new-side line numbers so the model can cite exact lines."""
    chunks = []
    used = 0
    for fd in files:
        if fd.status == "deleted":
            chunks.append(f"### {fd.path} (deleted)\n")
            continue
        lines = [f"### {fd.path} ({fd.status})"]
        new_line = 0
        for raw in fd.patch.splitlines():
            m = _HUNK.match(raw)
            if m:
                new_line = int(m.group(3))
                lines.append(raw)
                continue
            if raw.startswith(("diff --git", "index ", "--- ", "+++ ", "new file", "deleted file", "\\")):
                continue
            if raw.startswith("-"):
                lines.append(f"     -{raw[1:]}")
            elif raw.startswith("+"):
                lines.append(f"{new_line:>4} +{raw[1:]}")
                new_line += 1
            else:
                lines.append(f"{new_line:>4}  {raw[1:] if raw.startswith(' ') else raw}")
                new_line += 1
        block = "\n".join(lines) + "\n"
        if used + len(block) > max_chars:
            chunks.append(f"### {fd.path} ({fd.status}) [diff truncated: use read_file / get_diff to inspect]\n")
            continue
        used += len(block)
        chunks.append(block)
    return "\n".join(chunks)


def review_root(repo: Path, head: str, data_dir: Path) -> Path:
    """Directory whose files match `head`.

    Tools read files from disk, so if `head` is not what's checked out we materialise it in a
    detached worktree (cached per commit) instead of touching the user's working copy.
    """
    repo = repo.resolve()
    target = head_sha(repo, head)
    if target == head_sha(repo, "HEAD"):
        return repo
    wt = (data_dir / "worktrees" / f"{repo.name}-{target[:12]}").resolve()
    if not (wt / ".git").exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        git(repo, "worktree", "prune")
        git(repo, "worktree", "add", "--detach", "-f", str(wt), target)
    return wt
