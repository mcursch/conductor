"""GitHub REST helpers — PR creation and comments via httpx (no gh CLI needed)."""

from __future__ import annotations

import time

import httpx

API = "https://api.github.com"


class GitHubError(RuntimeError):
    pass


def _client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url=API,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30,
    )


def create_pr(
    token: str, slug: str, head: str, base: str, title: str, body: str
) -> dict:
    """Create a PR; returns {'url': html_url, 'number': int}. Idempotent-ish:
    if a PR for the branch already exists, return it instead of failing."""
    with _client(token) as client:
        resp = client.post(
            f"/repos/{slug}/pulls",
            json={"title": title, "head": head, "base": base, "body": body},
        )
        if resp.status_code == 422:
            owner = slug.split("/")[0]
            existing = client.get(
                f"/repos/{slug}/pulls",
                params={"head": f"{owner}:{head}", "state": "open"},
            )
            existing.raise_for_status()
            prs = existing.json()
            if prs:
                return {"url": prs[0]["html_url"], "number": prs[0]["number"]}
            raise GitHubError(f"PR creation failed: {resp.text}")
        resp.raise_for_status()
        data = resp.json()
        return {"url": data["html_url"], "number": data["number"]}


def comment_pr(token: str, slug: str, number: int, body: str) -> None:
    with _client(token) as client:
        resp = client.post(f"/repos/{slug}/issues/{number}/comments", json={"body": body})
        resp.raise_for_status()


def close_pr(token: str, slug: str, number: int) -> None:
    with _client(token) as client:
        resp = client.patch(f"/repos/{slug}/pulls/{number}", json={"state": "closed"})
        if resp.status_code not in (200, 404, 422):
            resp.raise_for_status()


def delete_branch(token: str, slug: str, branch: str) -> None:
    with _client(token) as client:
        resp = client.delete(f"/repos/{slug}/git/refs/heads/{branch}")
        if resp.status_code not in (204, 404, 422):
            resp.raise_for_status()


def merge_pr(token: str, slug: str, number: int, method: str = "squash") -> dict:
    """Merge a PR. Waits for GitHub to recompute mergeability (which is async
    after a force-push) before attempting. Returns {'merged': bool, 'error'?}."""
    with _client(token) as client:
        for _ in range(8):
            resp = client.get(f"/repos/{slug}/pulls/{number}")
            resp.raise_for_status()
            pr = resp.json()
            if pr.get("state") != "open":
                return {"merged": bool(pr.get("merged")), "error": "PR not open"}
            if pr.get("mergeable") is not None:
                if pr["mergeable"] is False:
                    return {"merged": False, "error": "GitHub reports the PR is not mergeable"}
                break
            time.sleep(1.5)  # mergeability still computing

        resp = client.put(
            f"/repos/{slug}/pulls/{number}/merge", json={"merge_method": method}
        )
        if resp.status_code == 200:
            return {"merged": True}
        return {"merged": False, "error": f"{resp.status_code}: {resp.text[:200]}"}


def list_open_conductor_prs(token: str, slug: str, base: str) -> list[dict]:
    """Open PRs targeting `base` whose head branch was created by Conductor.
    Returns [{'number', 'head', 'url'}]."""
    with _client(token) as client:
        resp = client.get(
            f"/repos/{slug}/pulls",
            params={"state": "open", "base": base, "per_page": 100},
        )
        resp.raise_for_status()
        prs = []
        for pr in resp.json():
            head = pr["head"]["ref"]
            if head.startswith("conductor/"):
                prs.append(
                    {"number": pr["number"], "head": head, "url": pr["html_url"]}
                )
        return prs
