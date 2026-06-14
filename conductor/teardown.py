"""Reverse everything a run created, from its saved state.

Used by both `--demo` in-run cleanup and the standalone `conductor cleanup`
command. Everything needed is read from the run's row in state.db (meta carries
base_branch, repo_slug, start_sha, linear_project_id; each task carries
linear_issue_id, branch, pr_number), so it works even after the run process has
exited. All deletions tolerate already-gone resources.
"""

from __future__ import annotations

import logging

from . import github_api, gitops
from .config import Config
from .linear_client import LinearClient
from .state import StateStore

log = logging.getLogger("conductor")


def teardown_run(cfg: Config, state: StateStore, run_id: str) -> dict:
    meta = state.get_run(run_id)["meta"]
    tasks = state.list_tasks(run_id)
    token = cfg.github_token
    slug = meta.get("repo_slug") or gitops.remote_slug(cfg.repo_path)
    base = meta.get("base_branch") or gitops.default_branch(cfg.repo_path)
    counts = {"issues": 0, "project": 0, "prs": 0, "branches": 0, "base_restored": False}

    # 1. Linear issues + project created by this run.
    linear = LinearClient(cfg.linear_api_key) if cfg.linear_api_key else None
    if linear:
        for t in tasks:
            if t.get("linear_issue_id"):
                try:
                    linear.delete_issue(t["linear_issue_id"])
                    counts["issues"] += 1
                    log.info("deleted Linear issue %s", t.get("linear_identifier"))
                except Exception as exc:
                    log.warning("could not delete issue %s: %s", t.get("linear_identifier"), exc)
        if meta.get("linear_project_id"):
            try:
                linear.delete_project(meta["linear_project_id"])
                counts["project"] = 1
                log.info("deleted Linear project")
            except Exception as exc:
                log.warning("could not delete Linear project: %s", exc)

    # 2. PRs + branches (remote and local).
    for t in tasks:
        if t.get("pr_number"):
            try:
                github_api.close_pr(token, slug, t["pr_number"])
                counts["prs"] += 1
            except Exception as exc:
                log.warning("could not close PR #%s: %s", t["pr_number"], exc)
        if t.get("branch"):
            try:
                github_api.delete_branch(token, slug, t["branch"])
                counts["branches"] += 1
            except Exception as exc:
                log.warning("could not delete remote branch %s: %s", t["branch"], exc)
            gitops.delete_local_branch(cfg.repo_path, t["branch"])

    # 3. Restore the base branch to its pre-run SHA.
    if meta.get("start_sha"):
        try:
            gitops.restore_base(cfg.repo_path, base, meta["start_sha"])
            counts["base_restored"] = True
            log.info("restored %s to original scaffold", base)
        except Exception as exc:
            log.warning("could not restore base branch: %s", exc)

    try:
        gitops.run_git(["worktree", "prune"], cfg.repo_path)
    except gitops.GitError:
        pass

    return counts
