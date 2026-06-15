"""CLI entrypoint: `conductor run --repo <path> [--spec project.md] ...`"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from dotenv import load_dotenv

from .config import build_config
from .dashboard.server import start_dashboard
from .pipeline import Pipeline
from .state import StateStore


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="conductor",
        description="Plan a repo's work with an orchestrator agent, post tasks to "
        "Linear, implement them with parallel worker agents, and open reviewed GitHub PRs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="Run the full pipeline")
    run.add_argument("--repo", required=True, help="Path to the target git repository")
    run.add_argument("--spec", help="Optional markdown file describing project intent")
    run.add_argument("--base-branch", help="Base branch for PRs (default: auto-detect)")
    run.add_argument("--team", help="Linear team key, e.g. ENG (default: $LINEAR_TEAM_KEY)")
    run.add_argument("--project-name", help="Name for the Linear project")
    run.add_argument("--no-linear", action="store_true", help="Skip Linear entirely")
    run.add_argument("--max-workers", type=int, help="Parallel worker agents (default 3)")
    run.add_argument("--port", type=int, help="Dashboard port (default 8400)")
    run.add_argument(
        "--demo",
        action="store_true",
        help="Demo mode: after the run, prompt in the dashboard to tear down "
        "everything this run created (Linear issues + project, branches, PRs) "
        "and restore the original scaffold so it can be run again.",
    )
    run.add_argument(
        "--merge",
        action="store_true",
        help="Add a final stage that merges the review-passed PRs into the base, "
        "resolving conflicts (sequential). You normally merge yourself — use with care.",
    )
    run.add_argument(
        "--branches",
        action="store_true",
        help="Use the branch-per-task + PR model instead of the default "
        "direct-to-main mode (parallel workers, reviewed PRs you merge yourself).",
    )
    # Direct-to-main is now the default; --direct kept as an accepted no-op.
    run.add_argument("--direct", action="store_true", help=argparse.SUPPRESS)

    check = sub.add_parser(
        "check-linear", help="Verify the Linear connection (no run, no writes)"
    )
    check.add_argument("--team", help="Linear team key (default: $LINEAR_TEAM_KEY)")

    sync = sub.add_parser(
        "sync",
        help="Rebase open Conductor PR branches onto the latest base, "
        "auto-resolving conflicts. Run after merging a PR.",
    )
    sync.add_argument("--repo", required=True, help="Path to the target git repository")
    sync.add_argument("--base-branch", help="Base branch (default: auto-detect)")
    sync.add_argument("--max-workers", type=int, help="Parallel rebases (default 3)")

    clean = sub.add_parser(
        "cleanup",
        help="Tear down everything a past run created (Linear issues + project, "
        "branches, PRs) and restore the original scaffold. Defaults to the most "
        "recent run.",
    )
    clean.add_argument("--repo", required=True, help="Path to the target git repository")
    clean.add_argument("--run-id", help="Specific run to clean up (default: latest)")
    clean.add_argument("--base-branch", help="Base branch (default: from run/auto-detect)")

    audit = sub.add_parser(
        "audit",
        help="Scan a repo and report what's broken, unfinished, or buggy "
        "(read-only). Add --fix to build PRs for the findings you approve.",
    )
    audit.add_argument("--repo", required=True, help="Path to the repository to audit")
    audit.add_argument("--spec", help="Optional spec to judge completeness against")
    audit.add_argument(
        "--fix",
        action="store_true",
        help="After auditing, approve findings in the dashboard and run worker "
        "agents to fix them (posts to Linear and opens reviewed PRs, like `run`).",
    )
    # --fix uses the full build pipeline, so it accepts the same knobs as `run`:
    audit.add_argument("--no-linear", action="store_true", help="(--fix) skip Linear")
    audit.add_argument("--team", help="(--fix) Linear team key")
    audit.add_argument("--base-branch", help="(--fix) base branch for PRs")
    audit.add_argument("--max-workers", type=int, help="(--fix) parallel workers")
    audit.add_argument("--port", type=int, help="(--fix) dashboard port")
    audit.add_argument("--demo", action="store_true", help="(--fix) offer teardown after")
    audit.add_argument(
        "--merge", action="store_true",
        help="(--fix) also merge the resulting cleared PRs, resolving conflicts",
    )
    audit.add_argument(
        "--branches", action="store_true",
        help="(--fix) use the branch-per-task + PR model instead of direct-to-main",
    )

    merge = sub.add_parser(
        "merge",
        help="Merge all open Conductor PRs into the base, in order, "
        "auto-resolving conflicts.",
    )
    merge.add_argument("--repo", required=True, help="Path to the target git repository")
    merge.add_argument("--base-branch", help="Base branch (default: auto-detect)")

    args = parser.parse_args()
    if args.command == "run":
        cmd_run(args)
    elif args.command == "check-linear":
        cmd_check_linear(args)
    elif args.command == "sync":
        cmd_sync(args)
    elif args.command == "cleanup":
        cmd_cleanup(args)
    elif args.command == "audit":
        cmd_audit(args)
    elif args.command == "merge":
        cmd_merge(args)


def cmd_merge(args) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from .merge import run_merge

    args.spec = None
    args.team = None
    args.project_name = None
    args.no_linear = True
    args.max_workers = None
    args.port = None
    args.demo = False
    args.merge = False  # this IS the merge command; no nested auto-merge flag
    cfg = build_config(args)  # require_github True — merging needs the token
    asyncio.run(run_merge(cfg))


def cmd_audit(args) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.fix:
        cmd_audit_fix(args)
        return

    from .audit import render_markdown, run_audit

    # Read-only report: no Linear, no GitHub token required.
    args.base_branch = None
    args.project_name = None
    args.team = None
    args.no_linear = True
    args.max_workers = None
    args.port = None
    args.demo = False
    args.branches = False
    cfg = build_config(args, require_github=False)

    # Serve the findings on a live dashboard page.
    state = StateStore(cfg.db_path)
    run_id = state.create_run(str(cfg.repo_path))
    state.set_phase(run_id, "auditing")
    _, port = start_dashboard(state, run_id, cfg.dashboard_port)
    state.update_meta(run_id, dashboard_port=port)
    print(f"\n  Audit dashboard: http://localhost:{port}/audit\n", flush=True)

    # Stream findings into the dashboard as each lens lands, with live progress.
    def on_progress(findings: list[dict], progress: dict) -> None:
        state.update_meta(
            run_id,
            audit={
                "findings": findings,
                "progress": progress,
                "cost": 0,
                "repo": cfg.repo_path.name,
                "done": False,
            },
        )

    result = asyncio.run(run_audit(cfg, on_progress=on_progress))
    state.update_meta(
        run_id,
        audit={
            "findings": result["findings"],
            "cost": result["cost"],
            "repo": cfg.repo_path.name,
            "done": True,
        },
    )
    state.set_phase(run_id, "audit_done")

    # Also drop the markdown artifact.
    out_path = cfg.repo_path / ".conductor" / "audit-report.md"
    out_path.write_text(render_markdown(cfg.repo_path.name, result["findings"]), encoding="utf-8")

    print(
        f"  {len(result['findings'])} findings · ~${result['cost']:.2f} · "
        f"view: http://localhost:{port}/audit · md: {out_path}"
    )
    try:
        input("\n  Audit dashboard serving — press Enter to exit.\n")
    except (EOFError, KeyboardInterrupt):
        pass


def cmd_audit_fix(args) -> None:
    """`conductor audit --fix`: audit, then build PRs for approved findings."""
    args.project_name = None  # not exposed on the audit subparser
    cfg = build_config(args)  # require_github True; Linear honored via --no-linear

    state = StateStore(cfg.db_path)
    run_id = state.create_run(str(cfg.repo_path))

    _, port = start_dashboard(state, run_id, cfg.dashboard_port)
    state.update_meta(run_id, dashboard_port=port)
    if port != cfg.dashboard_port:
        print(f"\n  Port {cfg.dashboard_port} was busy — using {port} instead.")
    print(f"\n  Dashboard: http://localhost:{port}\n", flush=True)

    pipeline = Pipeline(cfg, state, run_id)
    try:
        asyncio.run(pipeline.run_audit_fix())
    except KeyboardInterrupt:
        print("\nInterrupted. Run state is saved in .conductor/state.db.", file=sys.stderr)
        sys.exit(130)

    try:
        input("Run complete — dashboard still serving. Press Enter to exit.\n")
    except (EOFError, KeyboardInterrupt):
        pass


def cmd_cleanup(args) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from .teardown import teardown_run

    # cleanup reuses build_config's repo/GitHub validation; it doesn't need the
    # Linear gate (it deletes only what the saved run recorded).
    args.spec = None
    args.team = None
    args.project_name = None
    args.no_linear = True
    args.max_workers = None
    args.port = None
    args.demo = False
    cfg = build_config(args)

    state = StateStore(cfg.db_path)
    run_id = args.run_id or state.latest_run_id()
    if not run_id:
        raise SystemExit(f"No runs found in {cfg.db_path}. Nothing to clean up.")

    run = state.get_run(run_id)
    tasks = state.list_tasks(run_id)
    print(
        f"Cleaning up run {run_id} "
        f"({sum(1 for t in tasks if t.get('linear_issue_id'))} Linear issues, "
        f"{sum(1 for t in tasks if t.get('pr_number'))} PRs, "
        f"{sum(1 for t in tasks if t.get('branch'))} branches) ..."
    )
    counts = teardown_run(cfg, state, run_id)
    print(
        f"Done. Deleted {counts['issues']} issue(s), {counts['project']} project, "
        f"closed {counts['prs']} PR(s), removed {counts['branches']} branch(es); "
        f"base restored: {counts['base_restored']}."
    )


def cmd_sync(args) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from .sync import run_sync

    # sync doesn't touch Linear or the dashboard — fill in the fields
    # build_config expects so we can reuse its repo/GitHub validation.
    args.spec = None
    args.team = None
    args.project_name = None
    args.no_linear = True
    args.port = None
    cfg = build_config(args)
    asyncio.run(run_sync(cfg))


def cmd_check_linear(args) -> None:
    """Read-only probe: authenticate, resolve the team, and show the workflow
    states Conductor will move issues through. Creates nothing."""
    from .linear_client import LinearClient, LinearError

    load_dotenv()
    api_key = os.environ.get("LINEAR_API_KEY")
    team_key = args.team or os.environ.get("LINEAR_TEAM_KEY")
    if not api_key:
        raise SystemExit("LINEAR_API_KEY is not set (check your .env).")
    if not team_key:
        raise SystemExit("LINEAR_TEAM_KEY is not set and --team was not passed.")

    try:
        client = LinearClient(api_key)
        viewer = client.viewer()
        team = client.team(team_key)
    except LinearError as exc:
        raise SystemExit(f"Linear check FAILED: {exc}")
    except Exception as exc:  # network / auth (401) etc.
        raise SystemExit(f"Linear check FAILED ({type(exc).__name__}): {exc}")

    states = team["states"]
    print("Linear connection OK")
    print(f"  Authenticated as : {viewer['name']} <{viewer['email']}>")
    print(f"  Team             : {team['name']} ({team['key']})")
    print("  Issue states Conductor will use:")
    labels = {
        "todo": "To Do (created)",
        "in_progress": "In Progress (worker starts)",
        "in_review": "In Review (PR opened)",
        "done": "Done (available)",
    }
    missing = []
    for key, label in labels.items():
        ok = bool(states.get(key))
        print(f"    {'✓' if ok else '✗'} {label}")
        if not ok:
            missing.append(key)
    if missing:
        print(
            "  Note: this team has no workflow state of the expected type for: "
            + ", ".join(missing)
            + ". Conductor will skip those transitions but still create issues."
        )
    print("\n  Ready: `conductor run --repo <path>` will post issues to this team.")


def cmd_run(args) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    cfg = build_config(args)
    state = StateStore(cfg.db_path)
    run_id = state.create_run(str(cfg.repo_path))

    _, port = start_dashboard(state, run_id, cfg.dashboard_port)
    state.update_meta(run_id, dashboard_port=port)
    if port != cfg.dashboard_port:
        print(f"\n  Port {cfg.dashboard_port} was busy — using {port} instead.")
    print(f"\n  Dashboard: http://localhost:{port}\n", flush=True)

    pipeline = Pipeline(cfg, state, run_id)
    try:
        asyncio.run(pipeline.run())
    except KeyboardInterrupt:
        print("\nInterrupted. Run state is saved in .conductor/state.db.", file=sys.stderr)
        sys.exit(130)

    # Keep the dashboard up so the final report can be browsed.
    try:
        input("Run complete — dashboard still serving. Press Enter to exit.\n")
    except (EOFError, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    main()
