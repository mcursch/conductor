"""Demo: live-streaming audit dashboard (incremental findings + progress bar).

Shows off the streaming audit UX without spending a cent or waiting 5 minutes:

  * a throwaway git fixture repo is created with planted TODO/FIXME/HACK markers,
  * the REAL `run_audit` streaming path runs against it, with the REAL deterministic
    TODO scan and the REAL FastAPI dashboard,
  * only the paid, Claude-calling `auditor.audit_dimension` is swapped for a fake
    that streams turn-by-turn progress and returns canned findings on a fast clock.

So everything that actually changed — per-lens streaming, the progress payload,
the incremental render, the progress bar and lens chips — runs for real.

Run it:

    python3 -m demo.streaming_audit_demo            # from the repo root
    python3 demo/streaming_audit_demo.py --speed 2  # twice as fast
    python3 demo/streaming_audit_demo.py --slow     # leisurely, for recording

Then open the printed URL. Press Enter in the terminal to stop and clean up.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path
from types import SimpleNamespace

# Allow `python3 demo/streaming_audit_demo.py` (script run) as well as -m.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conductor.agents import auditor  # noqa: E402
from conductor.audit import run_audit  # noqa: E402
from conductor.dashboard.server import start_dashboard  # noqa: E402
from conductor.state import StateStore  # noqa: E402


# --------------------------------------------------------------------------- #
# Fixture repo: a tiny project with planted, realistic-looking problems.
# --------------------------------------------------------------------------- #

FIXTURE_FILES = {
    "README.md": (
        "# Taskflow\n\n"
        "A small task tracker.\n\n"
        "## Features\n"
        "- Create and list tasks\n"
        "- Export tasks to CSV\n"
        "- Import tasks from CSV  (not built yet)\n"
    ),
    "taskflow/__init__.py": '__version__ = "0.1.0"\n',
    "taskflow/api.py": (
        "import pandas as pd  # heavy dep, not declared in pyproject\n\n\n"
        "def list_tasks(store):\n"
        "    return list(store.values())\n\n\n"
        "def export(store):\n"
        "    # TODO: serialize tasks to CSV and return the path\n"
        "    raise NotImplementedError\n"
    ),
    "taskflow/auth.py": (
        "import sqlite3\n\n\n"
        "def find_user(db, username):\n"
        "    cur = db.cursor()\n"
        '    # FIXME: this interpolates user input straight into SQL\n'
        '    cur.execute("SELECT * FROM users WHERE name = \'%s\'" % username)\n'
        "    return cur.fetchone()\n\n\n"
        "def check_password(stored, given):\n"
        "    return stored == given  # HACK: non-constant-time comparison\n"
    ),
    "taskflow/utils.py": (
        "def add_tag(tag, tags=[]):  # mutable default argument\n"
        "    tags.append(tag)\n"
        "    return tags\n"
    ),
    "tests/test_api.py": (
        "from taskflow.api import export\n\n\n"
        "def test_export(tmp_path):\n"
        "    # currently fails: export() raises NotImplementedError\n"
        "    assert export({}) is not None\n"
    ),
}


def build_fixture_repo(root: Path) -> None:
    for rel, content in FIXTURE_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run = lambda *a: subprocess.run(  # noqa: E731
        a, cwd=str(root), check=True, capture_output=True, text=True
    )
    run("git", "init", "-q")
    run("git", "config", "user.email", "demo@example.com")
    run("git", "config", "user.name", "Conductor Demo")
    run("git", "add", "-A")
    run("git", "commit", "-q", "-m", "fixture")


# --------------------------------------------------------------------------- #
# Canned findings, keyed by the lens category, plus per-lens pacing so each
# lens lands at a different moment (proving findings pop in incrementally).
# --------------------------------------------------------------------------- #

CANNED = {
    "breakage": {
        "turns": 7,
        "cost": 0.12,
        "findings": [
            {
                "severity": "blocker",
                "file": "tests/test_api.py:5",
                "title": "test_export fails — export() raises NotImplementedError",
                "detail": "The test suite is red: test_export calls export({}), which "
                "raises NotImplementedError, so the whole module's tests fail.",
                "suggestion": "Implement export() (see the missing-feature finding).",
            },
            {
                "severity": "major",
                "file": "taskflow/api.py:1",
                "title": "Imports pandas, but pandas isn't a declared dependency",
                "detail": "api.py does `import pandas as pd` but pandas is absent from "
                "pyproject — a fresh install can't import the package.",
                "suggestion": "Add pandas to dependencies, or drop the import.",
            },
        ],
    },
    "missing": {
        "turns": 13,
        "cost": 0.21,
        "findings": [
            {
                "severity": "major",
                "file": "taskflow/api.py:7",
                "title": "export() is an unimplemented stub",
                "detail": "export() only raises NotImplementedError. The README lists "
                "'Export tasks to CSV' as a shipped feature.",
                "suggestion": "Serialize the task store to CSV and return the file path.",
            },
            {
                "severity": "minor",
                "file": "README.md:9",
                "title": "CSV import advertised but not implemented",
                "detail": "The README mentions importing tasks from CSV; there is no "
                "import function anywhere in taskflow/.",
                "suggestion": "Implement import_csv() or mark the feature as planned.",
            },
        ],
    },
    "bug": {
        "turns": 19,
        "cost": 0.34,
        "findings": [
            {
                "severity": "blocker",
                "file": "taskflow/auth.py:6",
                "title": "SQL injection in find_user()",
                "detail": "Username is string-formatted directly into the SQL query, "
                "allowing injection (e.g. `' OR '1'='1`).",
                "suggestion": "Use a parameterized query: cur.execute(sql, (username,)).",
            },
            {
                "severity": "major",
                "file": "taskflow/auth.py:11",
                "title": "Password compared with == (timing attack)",
                "detail": "check_password uses ==, which short-circuits and leaks timing "
                "information about the stored secret.",
                "suggestion": "Use hmac.compare_digest for constant-time comparison.",
            },
            {
                "severity": "minor",
                "file": "taskflow/utils.py:1",
                "title": "Mutable default argument in add_tag()",
                "detail": "The default `tags=[]` is shared across calls, so tags leak "
                "between unrelated invocations.",
                "suggestion": "Default to None and create a fresh list inside.",
            },
        ],
    },
}


def make_fake_audit_dimension(speed: float):
    """Return a drop-in replacement for auditor.audit_dimension that streams
    turn progress and returns canned findings — no Claude calls."""
    per_turn = 0.45 / max(speed, 0.01)

    async def fake_audit_dimension(cfg, dimension, on_turn=None):
        spec = CANNED.get(dimension["category"], {"turns": 6, "cost": 0.0, "findings": []})
        for turn in range(1, spec["turns"] + 1):
            await asyncio.sleep(per_turn)
            if on_turn is not None:
                on_turn(turn)
        findings = [dict(f, category=dimension["category"]) for f in spec["findings"]]
        return findings, spec["cost"]

    return fake_audit_dimension


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8400, help="dashboard port")
    parser.add_argument("--speed", type=float, default=1.0,
                        help="pacing multiplier (>1 faster, <1 slower)")
    parser.add_argument("--slow", action="store_true",
                        help="leisurely pacing, nice for screen recordings")
    parser.add_argument("--no-browser", action="store_true",
                        help="don't try to auto-open a browser")
    parser.add_argument("--keep", action="store_true",
                        help="leave the fixture repo on disk after exit")
    args = parser.parse_args()

    speed = 0.5 if args.slow else args.speed

    tmp = tempfile.mkdtemp(prefix="conductor-demo-")
    repo = Path(tmp)
    build_fixture_repo(repo)

    # Patch out only the paid agent call; everything else is the real code path.
    auditor.audit_dimension = make_fake_audit_dimension(speed)

    cfg = SimpleNamespace(repo_path=repo, auditor_model="demo (no API calls)")

    (repo / ".conductor").mkdir(exist_ok=True)
    state = StateStore(repo / ".conductor" / "state.db")
    run_id = state.create_run(str(repo))
    state.set_phase(run_id, "auditing")
    _, port = start_dashboard(state, run_id, args.port)
    state.update_meta(run_id, dashboard_port=port)

    url = f"http://localhost:{port}/audit"
    print("\n" + "=" * 64)
    print("  Conductor — streaming audit demo")
    print("  Open the dashboard and watch findings stream in:")
    print(f"\n      {url}\n")
    print("=" * 64 + "\n", flush=True)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    # Same on_progress wiring as `conductor audit` uses in cli.py.
    def on_progress(findings, progress):
        state.update_meta(run_id, audit={
            "findings": findings,
            "progress": progress,
            "cost": 0,
            "repo": repo.name,
            "done": False,
        })

    result = asyncio.run(run_audit(cfg, on_progress=on_progress))
    state.update_meta(run_id, audit={
        "findings": result["findings"],
        "cost": result["cost"],
        "repo": repo.name,
        "done": True,
    })
    state.set_phase(run_id, "audit_done")

    print(
        f"  Audit complete — {len(result['findings'])} findings, "
        f"~${result['cost']:.2f} (simulated). Dashboard still serving: {url}"
    )
    try:
        input("\n  Press Enter to stop the demo and clean up.\n")
    except (EOFError, KeyboardInterrupt):
        pass

    if not args.keep:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        print("  Cleaned up fixture repo.")
    else:
        print(f"  Fixture repo left at: {tmp}")


if __name__ == "__main__":
    main()
