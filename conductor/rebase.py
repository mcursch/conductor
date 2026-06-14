"""Shared rebase-with-agent-conflict-resolution, used by `sync` and `merge`.

Rebases a branch onto the latest base in an isolated worktree; whenever the
rebase pauses on a conflict, a resolver agent edits the conflict markers and the
rebase continues. On success the branch is force-pushed.
"""

from __future__ import annotations

from pathlib import Path

from . import gitops
from .agents import resolver
from .config import Config
from .util import slugify

# A rebase may stop on several commits, each possibly conflicting.
MAX_RESOLVE_ROUNDS = 8


async def rebase_branch_onto(
    cfg: Config, repo: Path, base: str, branch: str
) -> tuple[str, float]:
    """Returns (status, cost) where status is one of:
    'rebased'    — clean (or conflicts resolved) and force-pushed
    'unresolved' — conflicts the agent couldn't clear; rebase aborted
    'error'      — an unexpected failure; rebase aborted
    """
    dest = cfg.worktree_root / ("rebase-" + slugify(branch, 50))
    cost = 0.0
    gitops.add_worktree_for_branch(repo, dest, branch)
    try:
        status = gitops.rebase_onto_base(dest, base)
        rounds = 0
        while status == "conflict" and rounds < MAX_RESOLVE_ROUNDS:
            files = gitops.conflicted_files(dest)
            res = await resolver.resolve_conflicts(cfg, dest, branch, base, files)
            cost += res.cost_usd
            rounds += 1
            if gitops.files_with_markers(dest, files):
                continue  # resolver left markers — try again on the remainder
            gitops.stage_all(dest)
            status = gitops.rebase_continue(dest)

        if status == "conflict":
            gitops.rebase_abort(dest)
            return "unresolved", cost
        gitops.push(dest, branch)
        return "rebased", cost
    except Exception:
        gitops.rebase_abort(dest)
        return "error", cost
    finally:
        gitops.remove_worktree(repo, dest)
