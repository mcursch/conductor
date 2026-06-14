"""Git plumbing: worktrees, branches, commits, pushes, diffs.

All git is done deterministically by the harness. Worker agents are told to
write code only — they never run git themselves.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


def run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}:\n{proc.stderr.strip()}")
    return proc.stdout.strip()


def default_branch(repo: Path) -> str:
    try:
        ref = run_git(["symbolic-ref", "refs/remotes/origin/HEAD"], repo)
        return ref.rsplit("/", 1)[-1]
    except GitError:
        for candidate in ("main", "master"):
            try:
                run_git(["rev-parse", "--verify", candidate], repo)
                return candidate
            except GitError:
                continue
        raise GitError("Could not determine base branch; pass --base-branch")


def fetch(repo: Path) -> None:
    try:
        run_git(["fetch", "origin"], repo)
    except GitError:
        pass  # offline / no remote yet — work from local refs


def create_worktree(repo: Path, dest: Path, branch: str, base: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        remove_worktree(repo, dest)
    base_ref = base
    try:
        run_git(["rev-parse", "--verify", f"origin/{base}"], repo)
        base_ref = f"origin/{base}"
    except GitError:
        pass
    run_git(["worktree", "add", str(dest), "-b", branch, base_ref], repo)


def remove_worktree(repo: Path, dest: Path) -> None:
    try:
        run_git(["worktree", "remove", "--force", str(dest)], repo)
    except GitError:
        pass
    try:
        run_git(["worktree", "prune"], repo)
    except GitError:
        pass


def has_changes(worktree: Path) -> bool:
    return bool(run_git(["status", "--porcelain"], worktree))


def head_sha(worktree: Path) -> str:
    return run_git(["rev-parse", "HEAD"], worktree)


def commit_all(worktree: Path, message: str) -> None:
    run_git(["add", "-A"], worktree)
    run_git(
        [
            "-c", "user.name=Conductor",
            "-c", "user.email=conductor@localhost",
            "commit", "-m", message,
        ],
        worktree,
    )


def ahead_count(worktree: Path, base: str) -> int:
    base_ref = base
    try:
        run_git(["rev-parse", "--verify", f"origin/{base}"], worktree)
        base_ref = f"origin/{base}"
    except GitError:
        pass
    out = run_git(["rev-list", "--count", f"{base_ref}..HEAD"], worktree)
    return int(out)


def push(worktree: Path, branch: str) -> None:
    run_git(["push", "-u", "origin", branch, "--force-with-lease"], worktree)


def diff_against(worktree: Path, base: str) -> str:
    base_ref = base
    try:
        run_git(["rev-parse", "--verify", f"origin/{base}"], worktree)
        base_ref = f"origin/{base}"
    except GitError:
        pass
    return run_git(["diff", f"{base_ref}...HEAD"], worktree)


def remote_slug(repo: Path) -> str:
    """'owner/name' parsed from the origin remote (ssh or https)."""
    url = run_git(["remote", "get-url", "origin"], repo)
    url = url.removesuffix(".git")
    if url.startswith("git@"):            # git@github.com:owner/name
        return url.split(":", 1)[1]
    # https://github.com/owner/name
    parts = url.rstrip("/").split("/")
    return f"{parts[-2]}/{parts[-1]}"


# --------------------------------------------------------------- rebasing --
# Helpers for `conductor sync`: rebase an existing remote branch onto the
# latest base, with an agent resolving conflicts between rebase steps.


def _base_ref(worktree: Path, base: str) -> str:
    try:
        run_git(["rev-parse", "--verify", f"origin/{base}"], worktree)
        return f"origin/{base}"
    except GitError:
        return base


def add_worktree_for_branch(repo: Path, dest: Path, branch: str) -> None:
    """Check out an existing remote branch into a fresh worktree."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        remove_worktree(repo, dest)
    run_git(["worktree", "add", "-B", branch, str(dest), f"origin/{branch}"], repo)


def rebase_in_progress(worktree: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        p = Path(run_git(["rev-parse", "--git-path", name], worktree))
        if not p.is_absolute():
            p = worktree / p
        if p.exists():
            return True
    return False


def rebase_onto_base(worktree: Path, base: str) -> str:
    """Start a rebase. Returns 'ok' (clean) or 'conflict' (paused on conflict)."""
    ref = _base_ref(worktree, base)
    proc = subprocess.run(
        ["git", "rebase", ref], cwd=worktree, capture_output=True, text=True
    )
    if proc.returncode == 0:
        return "ok"
    if rebase_in_progress(worktree):
        return "conflict"
    raise GitError(f"git rebase {ref} failed:\n{proc.stderr or proc.stdout}")


def rebase_continue(worktree: Path) -> str:
    """Continue a rebase after staging resolutions. Returns 'ok' or 'conflict'."""
    env = {**os.environ, "GIT_EDITOR": "true"}  # don't open an editor for messages
    proc = subprocess.run(
        ["git", "rebase", "--continue"],
        cwd=worktree,
        capture_output=True,
        text=True,
        env=env,
    )
    if rebase_in_progress(worktree):
        return "conflict"
    if proc.returncode == 0:
        return "ok"
    raise GitError(f"git rebase --continue failed:\n{proc.stderr or proc.stdout}")


def rebase_abort(worktree: Path) -> None:
    try:
        run_git(["rebase", "--abort"], worktree)
    except GitError:
        pass


def conflicted_files(worktree: Path) -> list[str]:
    out = run_git(["diff", "--name-only", "--diff-filter=U"], worktree)
    return [line.strip() for line in out.splitlines() if line.strip()]


def files_with_markers(worktree: Path, files: list[str]) -> list[str]:
    """Of `files`, those that still contain conflict markers (resolver missed)."""
    bad = []
    for f in files:
        try:
            text = (worktree / f).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "<<<<<<<" in text or ">>>>>>>" in text:
            bad.append(f)
    return bad


def stage_all(worktree: Path) -> None:
    run_git(["add", "-A"], worktree)


# ----------------------------------------------------------- demo cleanup --


def current_sha(repo: Path, base: str) -> str:
    """SHA of the base branch at run start (prefer the remote ref)."""
    return run_git(["rev-parse", _base_ref(repo, base)], repo)


def delete_local_branch(repo: Path, branch: str) -> None:
    try:
        run_git(["branch", "-D", branch], repo)
    except GitError:
        pass


def restore_base(repo: Path, base: str, sha: str) -> None:
    """Force the remote base branch back to `sha` (undo any merged demo work)."""
    run_git(["push", "origin", f"{sha}:refs/heads/{base}", "--force"], repo)
