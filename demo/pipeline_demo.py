"""Demo: full pipeline dashboard (presenter mode) for the Conductor video.

Drives the REAL main dashboard (index.html) through the whole lifecycle —
planning -> epic approval -> decompose -> post -> parallel build -> done -> demo
cleanup — on a fast, repeatable clock, with NO Linear / GitHub / Claude calls.
Every visual is the real UI: the phase rail, the epic approval gate, the kanban
task board with its FLIP animations, the climbing cost ticker, the Linear/PR
links on cards, the review->fix cycle, and the one-click cleanup.

A real `conductor run` is ~15-20 min, costs tokens, and needs live Linear+GitHub.
This reproduces the footage in ~90s, take after take, so the build board films
cleanly for the walkthrough.

Two ways to run it:

    # Interactive (recommended for narration): you click the approval buttons.
    python3 -m demo.pipeline_demo

    # Hands-off (for a sizzle cut): auto-approves and plays straight through.
    python3 -m demo.pipeline_demo --auto

Useful flags:
    --demo        end on the one-click "Clean up & reset" cleanup beat
    --slow        leisurely pacing (good for talking over it)
    --speed 2     pacing multiplier (>1 faster, <1 slower)
    --port 8400   dashboard port
    --no-browser  don't try to auto-open a browser
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import shutil
import tempfile
import webbrowser
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conductor.dashboard.server import start_dashboard  # noqa: E402
from conductor.state import StateStore  # noqa: E402


# --------------------------------------------------------------------------- #
# The scripted story: a small "Linkly" URL-shortener service.
# --------------------------------------------------------------------------- #

PROJECT_SUMMARY = (
    "Linkly — a URL-shortener service (FastAPI + SQLite). The core shorten/redirect\n"
    "path works and is tested, but it has no auth, no abuse protection, and no usage\n"
    "analytics. The README promises per-link click stats that aren't built yet.\n\n"
    "Proposed work, highest-value first: lock the API down with authentication,\n"
    "add the missing analytics, and protect the redirect endpoint with rate limiting."
)

# Each epic carries an `auto` decision used only in --auto mode; in interactive
# mode the presenter clicks the buttons and these are ignored.
EPICS = [
    {
        "title": "User authentication",
        "summary": "Add signup/login with hashed passwords and session-based auth so "
                   "the management API isn't world-writable.",
        "rationale": "Right now anyone can create or delete links — this is the biggest risk.",
        "auto": "approved_pr",
        "tasks": [
            "Add signup and login endpoints",
            "Hash passwords with bcrypt",
            "Add session auth middleware",
        ],
    },
    {
        "title": "Link click analytics",
        "summary": "Record a click event on every redirect and expose per-link daily "
                   "totals via a stats endpoint — the feature the README already advertises.",
        "rationale": "Closes the gap between the documented behaviour and the code.",
        "auto": "approved",
        "tasks": [
            "Record click events on redirect",
            "Aggregate daily click stats",
        ],
    },
    {
        "title": "Rate limiting",
        "summary": "Protect the redirect and shorten endpoints with a token-bucket "
                   "limiter that returns 429 with a Retry-After header.",
        "rationale": "Prevents a single client from hammering the service.",
        "auto": "approved_pr",
        "tasks": [
            "Add a token-bucket rate limiter",
            "Return 429 with Retry-After",
        ],
    },
    {
        "title": "Dark-mode dashboard",
        "summary": "Add a theme toggle to the admin dashboard UI.",
        "rationale": "Nice-to-have polish; not load-bearing.",
        "auto": "rejected",
        "tasks": [
            "Add a theme toggle to the admin UI",
        ],
    },
]


class Clock:
    """Pacing helper. `unit` is one beat in seconds, scaled by --speed."""

    def __init__(self, speed: float):
        self.unit = 1.0 / max(speed, 0.01)

    async def beat(self, n: float = 1.0) -> None:
        await asyncio.sleep(n * self.unit)


async def cost_ticker(state: StateStore, run_id: str, stop: asyncio.Event) -> None:
    """Bump the cost of every actively-working task so the header total climbs
    smoothly while agents 'run'."""
    while not stop.is_set():
        for t in state.list_tasks(run_id):
            if t["status"] in ("in_progress", "reviewing"):
                state.add_task_cost(t["id"], round(random.uniform(0.03, 0.10), 4))
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.7)
        except asyncio.TimeoutError:
            pass


async def drive_pr_task(state, run_id, clock, sem, task_id, pr_number, cycles, slug):
    """A branch+PR task: implement -> open PR -> review (maybe fix) -> cleared.
    Ends 'awaiting human merge' — Conductor never merges for you."""
    async with sem:
        state.update_task(task_id, status="in_progress")
        await clock.beat(random.uniform(3.0, 5.0))

        # The card shows "PR #<n>", but the link opens the repo's pull-requests
        # list (a real page) rather than a per-number deep link that might 404.
        state.update_task(
            task_id,
            status="pr_open",
            branch=f"conductor/{task_id[:6]}",
            pr_number=pr_number,
            pr_url=f"https://github.com/{slug}/pulls",
        )
        await clock.beat(1.2)

        for cycle in range(1, cycles + 1):
            state.update_task(task_id, status="reviewing", review_cycles=cycle)
            await clock.beat(2.0)
            if cycle < cycles:
                # Reviewer requested changes -> worker fixes -> re-review.
                state.update_task(task_id, status="in_progress")
                await clock.beat(random.uniform(2.0, 3.0))

        state.update_task(task_id, status="review_passed")


async def drive_direct_chain(state, run_id, clock, task_ids):
    """Direct-to-main tasks run strictly sequentially, each committing onto the
    base so the next one builds on it. They end 'merged into base'."""
    for task_id in task_ids:
        state.update_task(task_id, status="in_progress")
        await clock.beat(random.uniform(2.5, 4.0))
        state.update_task(task_id, status="reviewing", review_cycles=1)
        await clock.beat(1.6)
        state.update_task(task_id, status="merged")
        await clock.beat(0.6)


async def drive(state: StateStore, run_id: str, args) -> None:
    clock = Clock(0.55 if args.slow else args.speed)
    slug = args.gh_slug
    linear_url = args.linear_url

    # ---- planning ----
    state.set_phase(run_id, "planning")
    await clock.beat(3.0)
    state.update_meta(run_id, project_summary=PROJECT_SUMMARY)
    await clock.beat(2.0)

    # ---- propose epics, await approval ----
    state.add_epics(run_id, EPICS)
    state.set_phase(run_id, "awaiting_approval")

    if args.auto:
        await clock.beat(2.5)
        for epic in state.list_epics(run_id):
            spec = next(e for e in EPICS if e["title"] == epic["title"])
            state.set_epic_decision(epic["id"], spec["auto"])
            await clock.beat(0.8)
        await clock.beat(1.2)
        state.set_phase(run_id, "approved")
    else:
        print("  ▸ Waiting for you to approve epics and click "
              "'Approve plan & start build'…", flush=True)
        while state.get_run(run_id)["phase"] != "approved":
            await asyncio.sleep(0.5)

    # Which epics survived approval, and how (direct vs PR)?
    epics = state.list_epics(run_id)
    approved = [e for e in epics if e["decision"] in ("approved", "approved_pr")]
    if not approved:
        print("  ▸ No epics approved — nothing to build.", flush=True)
        state.set_phase(run_id, "done")
        return

    # ---- decompose: each approved epic -> its tasks ----
    state.set_phase(run_id, "decomposing")
    await clock.beat(1.5)
    direct_ids: list[str] = []
    pr_ids: list[str] = []
    for epic in approved:
        spec = next(e for e in EPICS if e["title"] == epic["title"])
        via_pr = epic["decision"] == "approved_pr"
        for title in spec["tasks"]:
            tid = state.add_task(run_id, epic["id"], {"title": title}, via_pr=via_pr)
            (pr_ids if via_pr else direct_ids).append(tid)
            await clock.beat(0.5)

    # ---- post to Linear (simulated identifiers; links open the real project) ----
    state.set_phase(run_id, "posting")
    state.update_meta(run_id, linear_project_url=linear_url)
    for i, t in enumerate(state.list_tasks(run_id)):
        ident = f"ENG-{201 + i}"
        # The card id reads "ENG-20x"; the link opens the real Linear project page.
        state.update_task(
            t["id"],
            status="posted",
            linear_identifier=ident,
            linear_url=linear_url,
        )
        await clock.beat(0.4)
    await clock.beat(1.0)

    # ---- executing: parallel PR workers + sequential direct chain ----
    state.set_phase(run_id, "executing")
    stop = asyncio.Event()
    ticker = asyncio.create_task(cost_ticker(state, run_id, stop))

    sem = asyncio.Semaphore(args.max_workers)
    coros = []
    # Give the 2nd PR task two review cycles so the review->fix loop is on camera.
    for i, tid in enumerate(pr_ids):
        cycles = 2 if i == 1 else 1
        coros.append(drive_pr_task(state, run_id, clock, sem, tid, 41 + i, cycles, slug))
    if direct_ids:
        coros.append(drive_direct_chain(state, run_id, clock, direct_ids))

    await asyncio.gather(*coros)
    stop.set()
    await ticker

    await clock.beat(1.5)

    # ---- done (or park on the cleanup beat) ----
    if args.demo:
        state.set_phase(run_id, "awaiting_cleanup")
        if args.auto:
            await clock.beat(3.0)
            state.update_meta(run_id, cleanup_requested=True)
        else:
            print("  ▸ Click '🧹 Clean up & reset' on the dashboard to play the "
                  "teardown…", flush=True)
            while True:
                meta = state.get_run(run_id)["meta"]
                if meta.get("cleanup_requested") or meta.get("cleanup_skipped"):
                    break
                await asyncio.sleep(0.4)
        if state.get_run(run_id)["meta"].get("cleanup_requested"):
            state.set_phase(run_id, "cleaning")
            await clock.beat(4.0)
            state.set_phase(run_id, "cleaned")
        else:
            state.set_phase(run_id, "done")
    else:
        state.set_phase(run_id, "done")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8400)
    parser.add_argument("--speed", type=float, default=1.0,
                        help="pacing multiplier (>1 faster, <1 slower)")
    parser.add_argument("--slow", action="store_true", help="leisurely pacing")
    parser.add_argument("--auto", action="store_true",
                        help="auto-approve and play straight through (no clicking)")
    parser.add_argument("--demo", action="store_true",
                        help="end on the one-click cleanup beat")
    parser.add_argument("--max-workers", type=int, default=3,
                        help="parallel PR workers (board density)")
    parser.add_argument(
        "--gh-slug",
        default=os.environ.get("CONDUCTOR_DEMO_GH_SLUG", "acme/linkly"),
        help="GitHub repo 'owner/repo' the card 'PR #' links open (its /pulls "
             "page). Point it at a throwaway repo you own to make the links real. "
             "Env: CONDUCTOR_DEMO_GH_SLUG. Default is a cosmetic placeholder.",
    )
    parser.add_argument(
        "--linear-url",
        default=os.environ.get(
            "CONDUCTOR_DEMO_LINEAR_URL", "https://linear.app/acme/project/linkly"
        ),
        help="Linear project URL the header + card 'Linear' links open. Point it "
             "at a throwaway project to make the links real. "
             "Env: CONDUCTOR_DEMO_LINEAR_URL. Default is a cosmetic placeholder.",
    )
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    tmp = tempfile.mkdtemp(prefix="conductor-pipeline-demo-")
    repo = Path(tmp)
    (repo / ".conductor").mkdir(parents=True, exist_ok=True)

    state = StateStore(repo / ".conductor" / "state.db")
    run_id = state.create_run(str(repo))
    state.set_phase(run_id, "planning")
    _, port = start_dashboard(state, run_id, args.port)
    state.update_meta(run_id, dashboard_port=port)

    url = f"http://localhost:{port}/"
    print("\n" + "=" * 64)
    print("  Conductor — full pipeline demo (presenter mode)")
    print(f"\n      {url}\n")
    if not args.auto:
        print("  Interactive: approve epics in the dashboard, then click")
        print("  'Approve plan & start build' to kick off the parallel build.")
    print("=" * 64 + "\n", flush=True)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        asyncio.run(drive(state, run_id, args))
    except KeyboardInterrupt:
        pass

    total = sum(t["cost_usd"] for t in state.list_tasks(run_id))
    print(f"\n  Pipeline complete — {len(state.list_tasks(run_id))} tasks, "
          f"~${total:.2f} simulated agent cost. Dashboard still serving: {url}")
    try:
        input("\n  Press Enter to stop the demo and clean up.\n")
    except (EOFError, KeyboardInterrupt):
        pass
    shutil.rmtree(tmp, ignore_errors=True)
    print("  Cleaned up.")


if __name__ == "__main__":
    main()
