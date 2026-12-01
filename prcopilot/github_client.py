"""Minimal GitHub REST client (sync httpx)."""
from __future__ import annotations

import base64
import io
import zipfile

import httpx

API = "https://api.github.com"


class GitHubClient:
    def __init__(self, repo: str, token: str, *, api: str = API):
        if not token:
            raise ValueError("GITHUB_TOKEN is required for GitHub mode")
        self.repo = repo
        self.http = httpx.Client(base_url=api, timeout=30, follow_redirects=True, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pr-copilot",
        })

    def _r(self, method: str, path: str, **kw) -> httpx.Response:
        r = self.http.request(method, path, **kw)
        if r.status_code == 404:
            raise FileNotFoundError(path)
        if r.status_code >= 400:
            raise RuntimeError(f"GitHub {method} {path} -> {r.status_code}: {r.text[:300]}")
        return r

    def _paged(self, path: str, limit: int = 300) -> list[dict]:
        out: list[dict] = []
        page = 1
        while len(out) < limit:
            batch = self._r("GET", path, params={"per_page": 100, "page": page}).json()
            if not batch:
                break
            out += batch
            if len(batch) < 100:
                break
            page += 1
        return out

    def whoami(self) -> str:
        """Login the bot posts as. The Actions GITHUB_TOKEN cannot call /user and posts as github-actions[bot]."""
        if not hasattr(self, "_me"):
            try:
                self._me = self._r("GET", "/user").json()["login"]
            except (FileNotFoundError, RuntimeError, KeyError):
                self._me = "github-actions[bot]"
        return self._me

    # ---- PRs and comments ----
    def get_pr(self, number: int) -> dict:
        return self._r("GET", f"/repos/{self.repo}/pulls/{number}").json()

    def issue_comments(self, number: int) -> list[dict]:
        return self._paged(f"/repos/{self.repo}/issues/{number}/comments")

    def post_comment(self, number: int, body: str) -> dict:
        return self._r("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": body[:65000]}).json()

    def react(self, comment_id: int, content: str = "eyes") -> None:
        try:
            self._r("POST", f"/repos/{self.repo}/issues/comments/{comment_id}/reactions", json={"content": content})
        except RuntimeError:
            pass

    def post_review(self, number: int, commit_sha: str, body: str, comments: list[dict]) -> dict:
        payload = {"commit_id": commit_sha, "body": body[:65000], "event": "COMMENT", "comments": comments[:50]}
        try:
            return self._r("POST", f"/repos/{self.repo}/pulls/{number}/reviews", json=payload).json()
        except RuntimeError:
            # A comment on a line outside the diff makes GitHub reject the whole review: retry without inline comments.
            payload["comments"] = []
            return self._r("POST", f"/repos/{self.repo}/pulls/{number}/reviews", json=payload).json()

    def review_comments(self, number: int) -> list[dict]:
        return self._paged(f"/repos/{self.repo}/pulls/{number}/comments")

    def permission(self, user: str) -> str:
        try:
            return self._r("GET", f"/repos/{self.repo}/collaborators/{user}/permission").json().get("permission", "none")
        except (FileNotFoundError, RuntimeError):
            return "none"

    # ---- contents / branches ----
    def create_branch(self, name: str, sha: str) -> None:
        self._r("POST", f"/repos/{self.repo}/git/refs", json={"ref": f"refs/heads/{name}", "sha": sha})

    def get_file(self, path: str, ref: str) -> tuple[str, str]:
        d = self._r("GET", f"/repos/{self.repo}/contents/{path}", params={"ref": ref}).json()
        return base64.b64decode(d["content"]).decode("utf-8"), d["sha"]

    def put_file(self, path: str, text: str, branch: str, message: str, sha: str | None) -> dict:
        body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": branch}
        if sha:
            body["sha"] = sha
        return self._r("PUT", f"/repos/{self.repo}/contents/{path}", json=body).json()

    def create_pr(self, title: str, head: str, base: str, body: str) -> dict:
        return self._r("POST", f"/repos/{self.repo}/pulls", json={"title": title, "head": head, "base": base, "body": body}).json()

    # ---- CI ----
    def failed_ci_logs(self, number: int, max_chars: int = 8000) -> str:
        sha = self.get_pr(number)["head"]["sha"]
        runs = self._r("GET", f"/repos/{self.repo}/actions/runs", params={"head_sha": sha, "per_page": 20}).json().get("workflow_runs", [])
        out = []
        for run in runs:
            if run.get("conclusion") not in {"failure", "timed_out"}:
                continue
            jobs = self._r("GET", f"/repos/{self.repo}/actions/runs/{run['id']}/jobs").json().get("jobs", [])
            for job in jobs:
                if job.get("conclusion") != "failure":
                    continue
                try:
                    r = self.http.get(f"/repos/{self.repo}/actions/jobs/{job['id']}/logs")
                    text = r.text
                    if r.headers.get("content-type", "").startswith("application/zip"):
                        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                            text = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
                except httpx.HTTPError as e:
                    text = f"(could not fetch logs: {e})"
                out.append(f"=== {run['name']} / {job['name']} ===\n" + text[-3000:])
        return ("\n".join(out) or "No failed CI jobs for the head commit.")[:max_chars]
