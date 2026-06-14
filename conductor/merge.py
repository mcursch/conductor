"""`conductor merge`: merge all open Conductor PRs into the base, in order,
resolving conflicts along the way.

Merging is sequential by necessity: each merge advances the base, so the next
PR is rebased onto the new tip (conflicts resolved by an agent) before it is
merged. PRs whose conflicts can't be auto-resolved are skipped with a comment.
"""

from __future__ import annotations

import logging

from . import github_api, gitops, rebase
from .config import Config

log = logging.getLogger("conductor")


async def run_merge(cfg: Config) -> dict:
    base = cfg.base_branch or gitops.default_branch(cfg.repo_path)
    slug = gitops.remote_slug(cfg.repo_path)
    gitops.fetch(cfg.repo_path)

    prs = github_api.list_open_conductor_prs(cfg.github_token, slug, base)
    if not prs:
        log.info("No open Conductor PRs targeting '%s' — nothing to merge.", base)
        return {"results": [], "cost": 0.0}

    log.info(
        "Merging %d Conductor PR(s) into '%s' (sequential, %s, resolving conflicts) ...",
        len(prs),
        base,
        cfg.merge_method,
    )
    results = []
    total_cost = 0.0
    for pr in prs:
        # Refresh the base so this rebase targets the tip left by the prior merge.
        gitops.fetch(cfg.repo_path)
        log.info("[PR #%d] rebasing %s onto %s ...", pr["number"], pr["head"], base)
        status, cost = await rebase.rebase_branch_onto(cfg, cfg.repo_path, base, pr["head"])
        total_cost += cost

        if status != "rebased":
            github_api.comment_pr(
                cfg.github_token, slug, pr["number"],
                f"## ⚠️ Conductor merge\nCould not auto-resolve conflicts rebasing "
                f"onto `{base}`. Skipped — needs manual resolution.",
            )
            results.append({"number": pr["number"], "head": pr["head"], "result": status})
            log.info("[PR #%d] skipped (%s)", pr["number"], status)
            continue

        merged = github_api.merge_pr(cfg.github_token, slug, pr["number"], cfg.merge_method)
        if merged.get("merged"):
            results.append({"number": pr["number"], "head": pr["head"], "result": "merged"})
            log.info("[PR #%d] merged", pr["number"])
        else:
            results.append(
                {"number": pr["number"], "head": pr["head"], "result": "failed",
                 "error": merged.get("error")}
            )
            log.warning("[PR #%d] merge failed: %s", pr["number"], merged.get("error"))

    _print_report(results, total_cost)
    return {"results": results, "cost": total_cost}


def _print_report(results: list[dict], cost: float) -> None:
    merged = sum(1 for r in results if r["result"] == "merged")
    print("\n" + "=" * 60)
    print("CONDUCTOR MERGE COMPLETE")
    print("=" * 60)
    for r in results:
        print(f"  [{r['result']:>11}] PR #{r['number']}  {r['head']}")
        if r.get("error"):
            print(f"  {'':>14} {r['error'][:90]}")
    print("-" * 60)
    print(f"  {merged}/{len(results)} merged · ~${cost:.2f} resolver cost")
    print("=" * 60)
