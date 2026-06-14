"""Configuration: CLI args + .env, merged into one immutable Config."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


# Conventional spec locations searched inside the target repo when --spec is
# omitted, in priority order. Keeps the spec living with the project.
SPEC_CONVENTIONS = (
    ".conductor/spec.md",
    "CONDUCTOR.md",
    "PROJECT.md",
    "docs/PROJECT.md",
)


def discover_spec(repo_path: Path) -> Path | None:
    for rel in SPEC_CONVENTIONS:
        candidate = repo_path / rel
        if candidate.is_file():
            return candidate.resolve()
    return None


@dataclass(frozen=True)
class Config:
    repo_path: Path
    spec_path: Path | None
    base_branch: str | None  # None => auto-detect
    project_name: str | None
    demo: bool
    direct: bool

    use_linear: bool
    linear_api_key: str | None
    linear_team_key: str | None

    github_token: str | None

    planner_model: str
    decomposer_model: str
    worker_model: str
    reviewer_model: str
    auditor_model: str

    planner_effort: str
    decomposer_effort: str
    worker_effort: str
    reviewer_effort: str
    auditor_effort: str

    max_workers: int
    max_review_cycles: int
    dashboard_port: int

    auto_merge: bool
    merge_method: str

    db_path: Path
    worktree_root: Path


def build_config(args, *, require_github: bool = True) -> Config:
    load_dotenv()  # .env in the directory conductor is launched from

    repo_path = Path(args.repo).expanduser().resolve()
    if not (repo_path / ".git").exists():
        raise SystemExit(f"--repo {repo_path} is not a git repository")

    if args.spec:
        spec_arg = Path(args.spec).expanduser()
        if spec_arg.is_absolute():
            spec_path = spec_arg.resolve()
        else:
            # A relative --spec is interpreted inside the repo first (e.g.
            # `--repo path/to/proj --spec SPEC.md` -> path/to/proj/SPEC.md),
            # falling back to a path relative to the launch directory.
            in_repo = (repo_path / spec_arg).resolve()
            spec_path = in_repo if in_repo.exists() else spec_arg.resolve()
        if not spec_path.exists():
            raise SystemExit(f"--spec {args.spec} not found (looked in {repo_path} and CWD)")
    else:
        # No --spec: look for a conventional spec file inside the repo itself.
        spec_path = discover_spec(repo_path)
        if spec_path:
            print(f"  Using spec found in repo: {spec_path.relative_to(repo_path)}")

    use_linear = not args.no_linear
    linear_api_key = os.environ.get("LINEAR_API_KEY")
    linear_team_key = args.team or os.environ.get("LINEAR_TEAM_KEY")
    if use_linear and not (linear_api_key and linear_team_key):
        raise SystemExit(
            "Linear is enabled but LINEAR_API_KEY / LINEAR_TEAM_KEY are not set. "
            "Set them in .env, or pass --no-linear to run without Linear."
        )

    github_token = os.environ.get("GITHUB_TOKEN")
    if require_github and not github_token:
        raise SystemExit("GITHUB_TOKEN is not set (needed to open PRs). Set it in .env.")

    state_dir = repo_path / ".conductor"
    state_dir.mkdir(exist_ok=True)

    # Worktree root is keyed by the full repo path (not just its basename) so two
    # different repos that happen to share a directory name don't collide.
    repo_tag = f"{repo_path.name}-{hashlib.sha1(str(repo_path).encode()).hexdigest()[:8]}"

    return Config(
        repo_path=repo_path,
        spec_path=spec_path,
        base_branch=args.base_branch,
        project_name=args.project_name,
        demo=getattr(args, "demo", False),
        # Direct-to-main is the default; --branches opts back into the
        # branch-per-task + PR model.
        direct=not getattr(args, "branches", False),
        use_linear=use_linear,
        linear_api_key=linear_api_key,
        linear_team_key=linear_team_key,
        github_token=github_token,
        planner_model=os.environ.get("CONDUCTOR_PLANNER_MODEL", "opus"),
        # Decomposition is a structured "split into 2-6 tasks" job — Sonnet is
        # plenty and much faster than Opus. Override if you want Opus here too.
        decomposer_model=os.environ.get("CONDUCTOR_DECOMPOSER_MODEL", "sonnet"),
        worker_model=os.environ.get("CONDUCTOR_WORKER_MODEL", "sonnet"),
        reviewer_model=os.environ.get("CONDUCTOR_REVIEWER_MODEL", "sonnet"),
        auditor_model=os.environ.get("CONDUCTOR_AUDITOR_MODEL", "sonnet"),
        # Effort = reasoning depth per turn; lower is faster (fewer thinking
        # tokens, fewer tool round-trips). Speed-biased defaults — raise toward
        # "high"/"xhigh" for harder repos where quality matters more than speed.
        planner_effort=os.environ.get("CONDUCTOR_PLANNER_EFFORT", "high"),
        decomposer_effort=os.environ.get("CONDUCTOR_DECOMPOSER_EFFORT", "low"),
        worker_effort=os.environ.get("CONDUCTOR_WORKER_EFFORT", "medium"),
        reviewer_effort=os.environ.get("CONDUCTOR_REVIEWER_EFFORT", "medium"),
        auditor_effort=os.environ.get("CONDUCTOR_AUDITOR_EFFORT", "high"),
        max_workers=int(args.max_workers or os.environ.get("CONDUCTOR_MAX_WORKERS", 3)),
        max_review_cycles=int(os.environ.get("CONDUCTOR_MAX_REVIEW_CYCLES", 2)),
        dashboard_port=int(args.port or os.environ.get("CONDUCTOR_DASHBOARD_PORT", 8400)),
        auto_merge=getattr(args, "merge", False),
        merge_method=os.environ.get("CONDUCTOR_MERGE_METHOD", "squash"),
        db_path=state_dir / "state.db",
        worktree_root=Path.home() / ".cache" / "conductor" / "worktrees" / repo_tag,
    )
