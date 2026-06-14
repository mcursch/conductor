"""`conductor sync`: rebase open Conductor PR branches onto the latest base.

Run this after merging a Conductor PR. Each remaining open PR branch is rebased
onto the updated base in an isolated worktree; if the rebase conflicts, a
resolver agent fixes the conflict markers and the rebase continues. Clean
branches are force-pushed (which updates the PR); branches that can't be
auto-resolved are left untouched with an explanatory PR comment.
"""

from __future__ import annotations

import asyncio
import logging

from . import github_api, gitops, rebase
from .config import Config

log = logging.getLogger("conductor")


async def _sync_branch(cfg: Config, slug: str, base: str, pr: dict, sem: asyncio.Semaphore) -> dict:
    async with sem:
        branch = pr["head"]
        log.info("[%s] rebasing onto %s ...", branch, base)
        status, cost = await rebase.rebase_branch_onto(cfg, cfg.repo_path, base, branch)

        if status == "rebased":
            note = "Resolved conflicts." if cost else "No conflicts."
            github_api.comment_pr(
                cfg.github_token, slug, pr["number"],
                f"## 🔁 Conductor sync\nRebased onto latest `{base}` and "
                f"force-pushed. {note}",
            )
            log.info("[%s] rebased and pushed (%s)", branch, note)
        elif status == "unresolved":
            github_api.comment_pr(
                cfg.github_token, slug, pr["number"],
                f"## ⚠️ Conductor sync\nCould not auto-resolve the rebase onto "
                f"`{base}`. This branch needs manual conflict resolution.",
            )
            log.info("[%s] unresolved", branch)
        else:
            log.error("[%s] sync error during rebase", branch)
        return {"branch": branch, "result": status, "cost": cost}


async def run_sync(cfg: Config) -> None:
    gitops.fetch(cfg.repo_path)
    base = cfg.base_branch or gitops.default_branch(cfg.repo_path)
    slug = gitops.remote_slug(cfg.repo_path)

    prs = github_api.list_open_conductor_prs(cfg.github_token, slug, base)
    if not prs:
        log.info("No open Conductor PRs targeting '%s' — nothing to sync.", base)
        return

    log.info("Rebasing %d open Conductor PR(s) onto '%s' ...", len(prs), base)
    sem = asyncio.Semaphore(cfg.max_workers)
    results = await asyncio.gather(*(_sync_branch(cfg, slug, base, pr, sem) for pr in prs))

    total = sum(r["cost"] for r in results)
    print("\n" + "=" * 64)
    print("CONDUCTOR SYNC COMPLETE")
    print("=" * 64)
    for r in results:
        print(f"  [{r['result']:>11}] {r['branch']}")
        if r.get("error"):
            print(f"  {'':>14} {r['error'][:100]}")
    print("-" * 64)
    rebased = sum(1 for r in results if r["result"] == "rebased")
    print(f"  {rebased}/{len(results)} branches rebased cleanly · ~${total:.2f} resolver cost")
    print("=" * 64)
