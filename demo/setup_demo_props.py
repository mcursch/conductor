"""One-time setup of real 'props' so the pipeline demo's card links open real,
non-empty pages on camera.

It creates, in a throwaway repo/workspace you own:
  * a handful of real open GitHub PRs (real branches + commits), titled to match
    the demo's tasks, so the repo's /pulls page looks alive when clicked;
  * a real Linear project with one issue per task, so the project page is populated.

Then it prints the exact `CONDUCTOR_DEMO_*` values (and the run command) to feed
`pipeline_demo.py`. It records what it created in `demo/.demo_props.json`, so
`--teardown` can delete it all again.

Both integrations are independent — run with whichever credentials you have.

GitHub needs:  GITHUB_TOKEN (Contents + Pull requests: read/write on the repo)
               and --gh-slug owner/repo (a repo you own; can be empty or have a README).
Linear needs:  LINEAR_API_KEY and a team key (--team or LINEAR_TEAM_KEY).

Usage:
    # create the props
    python3 -m demo.setup_demo_props --gh-slug myhandle/linkly-demo --team ENG

    # only one side
    python3 -m demo.setup_demo_props --gh-slug myhandle/linkly-demo   # GitHub only
    python3 -m demo.setup_demo_props --team ENG                       # Linear only

    # tear everything down again
    python3 -m demo.setup_demo_props --teardown

Credentials are read from the environment and from a .env file (same as Conductor).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conductor.github_api import close_pr, create_pr, delete_branch  # noqa: E402
from conductor.linear_client import LinearClient  # noqa: E402
from demo.pipeline_demo import EPICS  # noqa: E402

PROPS_FILE = Path(__file__).resolve().parent / ".demo_props.json"
PROJECT_NAME = "Linkly (Conductor demo)"

API = "https://api.github.com"


def gh_client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url=API,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30,
    )


def _branch_slug(title: str) -> str:
    keep = [c.lower() if c.isalnum() else "-" for c in title]
    s = "".join(keep)
    while "--" in s:
        s = s.replace("--", "-")
    return s.strip("-")[:40]


def ensure_base(client: httpx.Client, slug: str) -> tuple[str, str]:
    """Return (base_branch, head_sha), bootstrapping an empty repo if needed."""
    repo = client.get(f"/repos/{slug}")
    repo.raise_for_status()
    base = repo.json().get("default_branch") or "main"

    ref = client.get(f"/repos/{slug}/git/ref/heads/{base}")
    if ref.status_code == 200:
        return base, ref.json()["object"]["sha"]

    # Empty repo: create the first commit on the default branch via Contents API.
    content = base64.b64encode(
        b"# Linkly\n\nThrowaway repo for the Conductor demo.\n"
    ).decode()
    put = client.put(
        f"/repos/{slug}/contents/README.md",
        json={"message": "Initial commit", "content": content, "branch": base},
    )
    put.raise_for_status()
    return base, put.json()["commit"]["sha"]


def setup_github(token: str, slug: str) -> list[dict]:
    """Open one filler PR per PR-routed task. Idempotent-ish: re-runs reuse
    existing branches/PRs rather than failing."""
    # PR-routed tasks = tasks of epics whose default decision opens a PR.
    pr_titles = [
        t for e in EPICS if e["auto"] == "approved_pr" for t in e["tasks"]
    ]
    made: list[dict] = []
    with gh_client(token) as client:
        base, base_sha = ensure_base(client, slug)
        print(f"  GitHub: base branch '{base}' on {slug}")
        for i, title in enumerate(pr_titles, 1):
            branch = f"conductor/demo-{i}-{_branch_slug(title)}"
            # Create the branch off base (422 => already exists, that's fine).
            r = client.post(
                f"/repos/{slug}/git/refs",
                json={"ref": f"refs/heads/{branch}", "sha": base_sha},
            )
            if r.status_code not in (201, 422):
                r.raise_for_status()
            # Put a distinct file on the branch so it differs from base.
            body = (
                f"Demo PR for **{title}**.\n\n"
                "Filler change so the Conductor demo's pull-requests page is "
                "populated. Safe to delete.\n"
            )
            path = f"demo/{branch.split('/')[-1]}.md"
            put = client.put(
                f"/repos/{slug}/contents/{path}",
                json={
                    "message": title,
                    "content": base64.b64encode(body.encode()).decode(),
                    "branch": branch,
                },
            )
            if put.status_code not in (200, 201, 422):
                put.raise_for_status()
            pr = create_pr(token, slug, head=branch, base=base, title=title, body=body)
            print(f"    PR #{pr['number']}  {title}")
            made.append({"number": pr["number"], "branch": branch, "url": pr["url"]})
    return made


def setup_linear(api_key: str, team_key: str) -> dict:
    """Create a project + one issue per task across the approved epics."""
    client = LinearClient(api_key)
    team = client.team(team_key)
    summary = "Throwaway project populated by demo/setup_demo_props.py."
    project = client.create_project(team["id"], PROJECT_NAME, description=summary)
    print(f"  Linear: project '{project['name']}' -> {project['url']}")
    issue_ids: list[str] = []
    for epic in EPICS:
        if epic["auto"] not in ("approved", "approved_pr"):
            continue
        for title in epic["tasks"]:
            issue = client.create_issue(
                team["id"], title, f"Part of: {epic['title']}.", project["id"]
            )
            issue_ids.append(issue["id"])
            print(f"    {issue['identifier']}  {title}")
    return {"project_id": project["id"], "project_url": project["url"], "issue_ids": issue_ids}


def teardown(props: dict, gh_token: str | None, linear_key: str | None) -> None:
    gh = props.get("github")
    if gh and gh.get("prs"):
        if not gh_token:
            print("  ! GITHUB_TOKEN not set — skipping GitHub teardown.")
        else:
            slug = gh["slug"]
            for pr in gh["prs"]:
                close_pr(gh_token, slug, pr["number"])
                delete_branch(gh_token, slug, pr["branch"])
                print(f"    closed PR #{pr['number']} and deleted {pr['branch']}")
    lin = props.get("linear")
    if lin:
        if not linear_key:
            print("  ! LINEAR_API_KEY not set — skipping Linear teardown.")
        else:
            client = LinearClient(linear_key)
            for iid in lin.get("issue_ids", []):
                client.delete_issue(iid)
            client.delete_project(lin["project_id"])
            print(f"    deleted Linear project + {len(lin.get('issue_ids', []))} issue(s)")


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gh-slug", help="GitHub 'owner/repo' to populate with filler PRs")
    parser.add_argument("--team", default=os.environ.get("LINEAR_TEAM_KEY"),
                        help="Linear team key (or set LINEAR_TEAM_KEY)")
    parser.add_argument("--teardown", action="store_true",
                        help="delete everything recorded in demo/.demo_props.json")
    args = parser.parse_args()

    gh_token = os.environ.get("GITHUB_TOKEN")
    linear_key = os.environ.get("LINEAR_API_KEY")

    if args.teardown:
        if not PROPS_FILE.exists():
            print(f"Nothing to tear down — {PROPS_FILE.name} not found.")
            return
        props = json.loads(PROPS_FILE.read_text())
        print("Tearing down demo props…")
        teardown(props, gh_token, linear_key)
        PROPS_FILE.unlink()
        print("Done.")
        return

    props: dict = {}
    if args.gh_slug:
        if not gh_token:
            raise SystemExit("GITHUB_TOKEN is not set (needed to open PRs).")
        print("Creating GitHub props…")
        prs = setup_github(gh_token, args.gh_slug)
        props["github"] = {"slug": args.gh_slug, "prs": prs}
    if args.team:
        if not linear_key:
            raise SystemExit("LINEAR_API_KEY is not set (needed to create the project).")
        print("Creating Linear props…")
        props["linear"] = setup_linear(linear_key, args.team)

    if not props:
        raise SystemExit(
            "Nothing to do. Pass --gh-slug (GitHub) and/or --team (Linear). "
            "See --help."
        )

    PROPS_FILE.write_text(json.dumps(props, indent=2))

    print("\n" + "=" * 64)
    print("  Props ready. Point the pipeline demo at them:\n")
    if "github" in props:
        print(f"    export CONDUCTOR_DEMO_GH_SLUG={props['github']['slug']}")
    if "linear" in props:
        print(f"    export CONDUCTOR_DEMO_LINEAR_URL={props['linear']['project_url']}")
    print("\n    uv run python demo/pipeline_demo.py --demo")
    print(f"\n  Recorded in {PROPS_FILE.name}. Tear down later with:")
    print("    uv run python demo/setup_demo_props.py --teardown")
    print("=" * 64)


if __name__ == "__main__":
    main()
